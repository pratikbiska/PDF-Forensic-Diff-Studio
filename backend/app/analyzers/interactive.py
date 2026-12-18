"""Interactive / structural element analysis.

Covers annotations, links, outline (bookmarks), AcroForm fields and XFA,
digital signatures (including ByteRange coverage of the file) and optional
content groups (layers).  Document-level JavaScript / OpenAction changes are
reported in the "structure" category.

Coordinate notes (verified empirically with PyMuPDF 1.27 on a /Rotate 90 page):
``Annot.rect`` and ``Widget.rect`` are in *unrotated* page space and are mapped
to display space with ``to_display``; ``Page.get_links()[i]["from"]`` is already
in display space and is used as-is.
"""
from __future__ import annotations

import difflib
import hashlib
import re
from collections import defaultdict
from typing import Any, Callable, Hashable, Iterable

from app.analyzers.base import AnalyzerContext, BaseAnalyzer, fitz, make_diff, to_display

try:  # pragma: no cover - pikepdf is a hard requirement but keep imports defensive
    import pikepdf as _pikepdf
except Exception:  # noqa: BLE001
    _pikepdf = None


def _is_stream(obj: Any) -> bool:
    """True only for real PDF stream objects.

    Every pikepdf ``Object`` exposes ``read_bytes`` (arrays, strings and
    dictionaries included), so ``hasattr(obj, "read_bytes")`` is useless as a
    type check: it must be an actual ``pikepdf.Stream``.
    """
    if obj is None or _pikepdf is None:
        return False
    try:
        return isinstance(obj, _pikepdf.Stream)
    except Exception:  # noqa: BLE001
        return False


def _is_array(obj: Any) -> bool:
    if obj is None or _pikepdf is None:
        return False
    try:
        return isinstance(obj, _pikepdf.Array)
    except Exception:  # noqa: BLE001
        return False
from app.models.schema import Difference

ANALYZER = "interactive"

_SKIP_ANNOT_TYPES = {"Link", "Widget", "Popup"}
_BYTERANGE_RE = re.compile(rb"/ByteRange\s*\[\s*(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s*\]")
_AGGREGATE_THRESHOLD = 25
_SIG_WIDGET_TYPE = 6  # fitz.PDF_WIDGET_TYPE_SIGNATURE
_LINK_KINDS = {0: "none", 1: "goto", 2: "uri", 3: "launch", 4: "named", 5: "gotor"}
_EXTERNAL_LINK_KINDS = ("uri", "launch", "gotor")


# --------------------------------------------------------------------------- generic helpers


def _safe(fn: Callable[[], Any], default: Any = None) -> Any:
    try:
        return fn()
    except Exception:  # noqa: BLE001 - forensic code must survive malformed files
        return default


def _rect_tuple(rect: Any) -> tuple[float, float, float, float] | None:
    if rect is None:
        return None
    try:
        if hasattr(rect, "x0"):
            vals = (rect.x0, rect.y0, rect.x1, rect.y1)
        else:
            vals = tuple(list(rect)[:4])
        x0, y0, x1, y1 = (float(v) for v in vals)
        return (round(min(x0, x1), 2), round(min(y0, y1), 2), round(max(x0, x1), 2), round(max(y0, y1), 2))
    except Exception:  # noqa: BLE001
        return None


def _display_rect(page: Any, rect: Any) -> tuple[float, float, float, float] | None:
    """Map an unrotated page rect (annot.rect / widget.rect) into display space."""
    try:
        return _rect_tuple(to_display(page, rect))
    except Exception:  # noqa: BLE001
        try:
            return _rect_tuple(rect * page.rotation_matrix)
        except Exception:  # noqa: BLE001
            return _rect_tuple(rect)


def _rkey(rect: tuple[float, float, float, float] | None, q: float = 2.0) -> tuple | None:
    if rect is None:
        return None
    return tuple(int(round(v / q)) for v in rect)


def _moved(a: tuple | None, b: tuple | None, tol: float) -> bool:
    if a is None or b is None:
        return False
    return any(abs(x - y) > tol for x, y in zip(a, b))


def _moved_on(page_a: Any, page_b: Any, a: tuple | None, b: tuple | None, tol: float) -> bool:
    """Like ``_moved`` but a pure /Rotate change between the two pages is not
    reported as a move (the container analyzer already reports the rotation):
    when rotations differ, rects are compared in unrotated page space."""
    try:
        if a is not None and b is not None and page_a is not None and page_b is not None \
                and int(page_a.rotation) != int(page_b.rotation):
            ua = _rect_tuple(fitz.Rect(a) * page_a.derotation_matrix)
            ub = _rect_tuple(fitz.Rect(b) * page_b.derotation_matrix)
            return _moved(ua, ub, tol)
    except Exception:  # noqa: BLE001
        pass
    return _moved(a, b, tol)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _txt(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, bytes):
        return value.decode("latin-1", errors="replace")
    if isinstance(value, (list, tuple)):
        return [_txt(v) for v in value]
    return _safe(lambda: str(value), repr(value))


def _match(
    left: list[dict],
    right: list[dict],
    keyfns: Iterable[Callable[[dict], Hashable]],
) -> tuple[list[tuple[dict, dict, int]], list[dict], list[dict]]:
    """Greedy multi-pass matching on stable keys.

    Returns (pairs with the pass index that matched them, unmatched_left, unmatched_right).
    A key function returning None never matches.
    """
    rem_l, rem_r = list(left), list(right)
    pairs: list[tuple[dict, dict, int]] = []
    for pass_no, fn in enumerate(keyfns):
        buckets: dict[Hashable, list[dict]] = defaultdict(list)
        for r in rem_r:
            k = _safe(lambda r=r: fn(r))
            if k is not None:
                buckets[k].append(r)
        still_l: list[dict] = []
        used: set[int] = set()
        for item in rem_l:
            k = _safe(lambda item=item: fn(item))
            cand = buckets.get(k) if k is not None else None
            if cand:
                r = cand.pop(0)
                used.add(id(r))
                pairs.append((item, r, pass_no))
            else:
                still_l.append(item)
        rem_l = still_l
        rem_r = [r for r in rem_r if id(r) not in used]
    return pairs, rem_l, rem_r


def _changed_fields(a: dict, b: dict, fields: Iterable[str]) -> dict[str, tuple[Any, Any]]:
    return {f: (a.get(f), b.get(f)) for f in fields if a.get(f) != b.get(f)}


def _page_maps(ctx: AnalyzerContext) -> tuple[dict[int, int], dict[int, int]]:
    b2c: dict[int, int] = {}
    c2b: dict[int, int] = {}
    for row in ctx.alignment:
        if row.baseline_page is not None and row.candidate_page is not None:
            b2c[row.baseline_page] = row.candidate_page
            c2b[row.candidate_page] = row.baseline_page
    return b2c, c2b


def _dxdy(a: tuple | None, b: tuple | None) -> dict[str, float | None]:
    if a is None or b is None:
        return {"dx": None, "dy": None}
    return {"dx": round(b[0] - a[0], 2), "dy": round(b[1] - a[1], 2)}


# --------------------------------------------------------------------------- analyzer


class InteractiveAnalyzer(BaseAnalyzer):
    name = ANALYZER

    def __init__(self) -> None:
        self._widget_index: dict[str, dict[str, dict]] = {}

    def analyze(self, ctx: AnalyzerContext) -> list[Difference]:
        diffs: list[Difference] = []
        self._widget_index = {}
        for label, section in (
            ("annotations", self._annotations),
            ("links", self._links),
            ("outline", self._outline),
            ("forms", self._forms),
            ("xfa", self._xfa),
            ("signatures", self._signatures),
            ("layers", self._layers),
            ("javascript", self._javascript),
        ):
            try:
                diffs.extend(section(ctx))
            except Exception as exc:  # noqa: BLE001
                ctx.warnings.append(f"interactive: {label} comparison failed: {exc}")
        return diffs

    # ======================================================================= annotations
    @staticmethod
    def _collect_annots(page: Any) -> list[dict]:
        out: list[dict] = []
        annots = _safe(lambda: list(page.annots()), []) or []
        for a in annots:
            try:
                atype = a.type[1] if a.type else "Unknown"
                if atype in _SKIP_ANNOT_TYPES:
                    continue
                info = _safe(lambda a=a: a.info, {}) or {}
                colors = _safe(lambda a=a: a.colors, {}) or {}
                flags = _safe(lambda a=a: int(a.flags), 0) or 0
                out.append(
                    {
                        "type": atype,
                        "rect": _display_rect(page, a.rect),
                        "content": info.get("content", "") or "",
                        "title": info.get("title", "") or "",
                        "subject": info.get("subject", "") or "",
                        "name": info.get("name", "") or "",
                        "modDate": info.get("modDate", "") or "",
                        "stroke": [round(float(x), 3) for x in (colors.get("stroke") or [])],
                        "fill": [round(float(x), 3) for x in (colors.get("fill") or [])],
                        "flags": flags,
                        "hidden": bool(flags & 2),
                        "opacity": _safe(lambda a=a: round(float(a.opacity), 3), None),
                    }
                )
            except Exception:  # noqa: BLE001
                continue
        return out

    def _annotations(self, ctx: AnalyzerContext) -> list[Difference]:
        out: list[Difference] = []
        tol = float(ctx.options.position_tolerance)
        props = ("content", "title", "subject", "name", "stroke", "fill", "flags", "opacity", "modDate")
        for b0, c0, _row in ctx.matched_pairs():
            pb = _safe(lambda b0=b0: ctx.baseline.fitz[b0])
            pc = _safe(lambda c0=c0: ctx.candidate.fitz[c0])
            if pb is None or pc is None:
                continue
            la, lc = self._collect_annots(pb), self._collect_annots(pc)
            if not la and not lc:
                continue
            pairs, removed, added = _match(
                la,
                lc,
                [
                    lambda r: (r["type"], _rkey(r["rect"]), r["content"]),
                    lambda r: (r["type"], _rkey(r["rect"])),
                    lambda r: (r["type"], r["content"], r["title"], r["subject"]),
                    lambda r: (r["type"], r["name"]) if r["name"] else None,
                ],
            )
            for a, b, _p in pairs:
                changed = _changed_fields(a, b, props)
                moved = _moved_on(pb, pc, a["rect"], b["rect"], tol)
                loc = dict(
                    b_page0=b0,
                    b_bbox=a["rect"],
                    c_page0=c0,
                    c_bbox=b["rect"],
                    b_path=f"page/{b0 + 1}/annots/{a['type']}",
                    c_path=f"page/{c0 + 1}/annots/{b['type']}",
                )
                if changed:
                    only_date = set(changed) == {"modDate"}
                    sev = "major" if ("content" in changed or "flags" in changed) else ("info" if only_date else "minor")
                    out.append(
                        make_diff(
                            ctx,
                            analyzer=ANALYZER,
                            category="annotations",
                            change_type="modified",
                            severity=sev,
                            title=f"{a['type']} annotation modified",
                            description="Changed: " + ", ".join(sorted(changed)),
                            before={k: v[0] for k, v in changed.items()},
                            after={k: v[1] for k, v in changed.items()},
                            details={"type": a["type"], "moved": moved, "rect_before": a["rect"],
                                     "rect_after": b["rect"]},
                            **loc,
                        )
                    )
                elif moved:
                    out.append(
                        make_diff(
                            ctx,
                            analyzer=ANALYZER,
                            category="annotations",
                            change_type="moved",
                            severity="minor",
                            title=f"{a['type']} annotation moved",
                            before=a["rect"],
                            after=b["rect"],
                            details={"type": a["type"], **_dxdy(a["rect"], b["rect"])},
                            **loc,
                        )
                    )
            for a in removed:
                out.append(
                    make_diff(
                        ctx,
                        analyzer=ANALYZER,
                        category="annotations",
                        change_type="removed",
                        severity="major",
                        title=f"{a['type']} annotation removed",
                        description=(a["content"] or "")[:200],
                        before=a,
                        b_page0=b0,
                        b_bbox=a["rect"],
                        c_page0=c0,
                        b_path=f"page/{b0 + 1}/annots/{a['type']}",
                    )
                )
            for b in added:
                out.append(
                    make_diff(
                        ctx,
                        analyzer=ANALYZER,
                        category="annotations",
                        change_type="added",
                        severity="major",
                        title=f"{b['type']} annotation added",
                        description=(b["content"] or "")[:200],
                        after=b,
                        b_page0=b0,
                        c_page0=c0,
                        c_bbox=b["rect"],
                        c_path=f"page/{c0 + 1}/annots/{b['type']}",
                    )
                )
        return out

    # ======================================================================= links
    @staticmethod
    def _collect_links(page: Any, page_map: dict[int, int] | None) -> list[dict]:
        out: list[dict] = []
        for ln in _safe(lambda: page.get_links(), []) or []:
            try:
                kind = int(ln.get("kind", 0))
                target_page = ln.get("page")
                mapped_page: Any = target_page
                if page_map is not None and isinstance(target_page, int) and target_page >= 0:
                    mapped_page = page_map.get(target_page, f"unaligned:{target_page}")
                if kind == 2:
                    target = f"uri:{ln.get('uri', '')}"
                elif kind == 1:
                    target = f"page:{mapped_page}"
                elif kind == 5:
                    target = f"file:{ln.get('file', '')}#{ln.get('page', '')}"
                elif kind == 3:
                    target = f"launch:{ln.get('file', '') or ln.get('uri', '')}"
                elif kind == 4:
                    target = f"named:{ln.get('name', '') or ln.get('nameddest', '')}"
                else:
                    target = f"kind{kind}"
                out.append(
                    {
                        "kind": _LINK_KINDS.get(kind, str(kind)),
                        "target": target,
                        "uri": ln.get("uri"),
                        "page": target_page + 1 if isinstance(target_page, int) and target_page >= 0 else None,
                        "file": ln.get("file"),
                        "nameddest": ln.get("nameddest") or ln.get("name"),
                        # get_links() "from" is already in display (rotated) space
                        "rect": _rect_tuple(ln.get("from")),
                    }
                )
            except Exception:  # noqa: BLE001
                continue
        return out

    @staticmethod
    def _link_public(link: dict) -> dict:
        return {k: v for k, v in link.items() if v is not None and k != "target"}

    def _links(self, ctx: AnalyzerContext) -> list[Difference]:
        out: list[Difference] = []
        tol = float(ctx.options.position_tolerance)
        b2c, _ = _page_maps(ctx)
        for b0, c0, _row in ctx.matched_pairs():
            pb = _safe(lambda b0=b0: ctx.baseline.fitz[b0])
            pc = _safe(lambda c0=c0: ctx.candidate.fitz[c0])
            if pb is None or pc is None:
                continue
            # baseline internal targets are mapped into candidate page numbering through the alignment
            lb = self._collect_links(pb, b2c)
            lc = self._collect_links(pc, None)
            if not lb and not lc:
                continue
            pairs, removed, added = _match(
                lb,
                lc,
                [
                    lambda r: (r["target"], _rkey(r["rect"])),
                    lambda r: _rkey(r["rect"]),
                    lambda r: r["target"],
                ],
            )
            for a, b, _p in pairs:
                loc = dict(
                    b_page0=b0,
                    b_bbox=a["rect"],
                    c_page0=c0,
                    c_bbox=b["rect"],
                    b_path=f"page/{b0 + 1}/links",
                    c_path=f"page/{c0 + 1}/links",
                )
                if a["target"] != b["target"]:
                    external = a["kind"] in _EXTERNAL_LINK_KINDS or b["kind"] in _EXTERNAL_LINK_KINDS
                    out.append(
                        make_diff(
                            ctx,
                            analyzer=ANALYZER,
                            category="links",
                            change_type="modified",
                            severity="major" if external else "minor",
                            title="Link target changed",
                            description=f"Link destination changed from {a['target']} to {b['target']}.",
                            before=self._link_public(a),
                            after=self._link_public(b),
                            details={"moved": _moved_on(pb, pc, a["rect"], b["rect"], tol)},
                            **loc,
                        )
                    )
                elif _moved_on(pb, pc, a["rect"], b["rect"], tol):
                    out.append(
                        make_diff(
                            ctx,
                            analyzer=ANALYZER,
                            category="links",
                            change_type="moved",
                            severity="minor",
                            title="Link area moved",
                            description=f"Link to {b['target']} moved.",
                            before=a["rect"],
                            after=b["rect"],
                            details={"target": b["target"], **_dxdy(a["rect"], b["rect"])},
                            **loc,
                        )
                    )
            for a in removed:
                ext = a["kind"] in _EXTERNAL_LINK_KINDS
                out.append(
                    make_diff(
                        ctx,
                        analyzer=ANALYZER,
                        category="links",
                        change_type="removed",
                        severity="major" if ext else "minor",
                        title="Link removed",
                        description=f"Link to {a['target']} removed.",
                        before=self._link_public(a),
                        b_page0=b0,
                        b_bbox=a["rect"],
                        c_page0=c0,
                        b_path=f"page/{b0 + 1}/links",
                    )
                )
            for b in added:
                ext = b["kind"] in _EXTERNAL_LINK_KINDS
                out.append(
                    make_diff(
                        ctx,
                        analyzer=ANALYZER,
                        category="links",
                        change_type="added",
                        severity="major" if ext else "minor",
                        title="Link added",
                        description=f"New link to {b['target']}.",
                        after=self._link_public(b),
                        b_page0=b0,
                        c_page0=c0,
                        c_bbox=b["rect"],
                        c_path=f"page/{c0 + 1}/links",
                    )
                )
        return out

    # ======================================================================= outline
    @staticmethod
    def _collect_outline(doc: Any) -> list[dict]:
        toc = _safe(lambda: doc.fitz.get_toc(simple=False), []) or []
        entries: list[dict] = []
        counters: list[int] = []
        chain: list[str] = []
        seen: dict[tuple, int] = defaultdict(int)
        for item in toc:
            try:
                level = max(1, int(item[0]))
                title = str(item[1] or "").strip()
                page = int(item[2]) if item[2] is not None else -1
                dest = item[3] if len(item) > 3 and isinstance(item[3], dict) else {}
            except Exception:  # noqa: BLE001
                continue
            level = min(level, len(counters) + 1)  # normalise malformed level jumps
            counters = counters[:level]
            chain = chain[: level - 1]
            if len(counters) < level:
                counters.append(0)
            counters[level - 1] += 1
            chain.append(title)
            key = tuple(chain)
            seen[key] += 1
            entries.append(
                {
                    "path": "outline/" + "/".join(str(c) for c in counters),
                    "level": level,
                    "title": title,
                    "page": page,  # 1-based; -1 = no page destination
                    "uri": dest.get("uri") if dest else None,
                    "key": key + (seen[key],),
                }
            )
        return entries

    def _outline(self, ctx: AnalyzerContext) -> list[Difference]:
        ob, oc = self._collect_outline(ctx.baseline), self._collect_outline(ctx.candidate)
        if not ob and not oc:
            return []
        b2c, _ = _page_maps(ctx)
        out: list[Difference] = []
        nb, nc = ctx.baseline.info.page_count, ctx.candidate.info.page_count

        def mapped(page: int) -> Any:
            if page is None or page < 1:
                return page
            return (b2c[page - 1] + 1) if (page - 1) in b2c else f"deleted:{page}"

        def loc_page(p: int, n: int) -> int | None:
            return p - 1 if p and 1 <= p <= n else None

        pairs, removed, added = _match(
            ob,
            oc,
            [
                lambda r: r["key"],  # same title chain (and occurrence)
                lambda r: r["path"],  # same tree position, different title -> renamed
            ],
        )
        for a, b, p in pairs:
            changes: dict[str, tuple[Any, Any]] = {}
            if p == 1:
                changes["title"] = (a["title"], b["title"])
            if mapped(a["page"]) != b["page"]:
                changes["page"] = (a["page"], b["page"])
            if a["uri"] != b["uri"]:
                changes["uri"] = (a["uri"], b["uri"])
            if changes:
                title = "Outline entry renamed" if "title" in changes else "Outline entry target changed"
                before = {"title": a["title"]}
                before.update({k: v[0] for k, v in changes.items()})
                after = {"title": b["title"]}
                after.update({k: v[1] for k, v in changes.items()})
                out.append(
                    make_diff(
                        ctx,
                        analyzer=ANALYZER,
                        category="outline",
                        change_type="modified",
                        severity="minor",
                        title=title,
                        description=f"Bookmark '{a['title']}': "
                        + ", ".join(f"{k} {v[0]!r} -> {v[1]!r}" for k, v in changes.items()),
                        before=before,
                        after=after,
                        b_page0=loc_page(a["page"], nb),
                        c_page0=loc_page(b["page"], nc),
                        b_path=a["path"],
                        c_path=b["path"],
                    )
                )
            elif p == 0 and a["path"] != b["path"]:
                out.append(
                    make_diff(
                        ctx,
                        analyzer=ANALYZER,
                        category="outline",
                        change_type="moved",
                        severity="info",
                        title="Outline entry repositioned",
                        description=f"Bookmark '{a['title']}' moved from {a['path']} to {b['path']}.",
                        before=a["path"],
                        after=b["path"],
                        b_path=a["path"],
                        c_path=b["path"],
                    )
                )
        for side, items in (("removed", removed), ("added", added)):
            if not items:
                continue
            is_removed = side == "removed"
            if len(items) > _AGGREGATE_THRESHOLD:
                listing = [{"path": e["path"], "title": e["title"], "page": e["page"]} for e in items[:200]]
                out.append(
                    make_diff(
                        ctx,
                        analyzer=ANALYZER,
                        category="outline",
                        change_type=side,
                        severity="minor",
                        title=f"Outline entries {side}",
                        description=f"{len(items)} bookmark entries {side}.",
                        before=listing if is_removed else None,
                        after=None if is_removed else listing,
                        details={"occurrences": len(items)},
                        b_path="outline" if is_removed else None,
                        c_path=None if is_removed else "outline",
                    )
                )
                continue
            for e in items:
                pub = {"title": e["title"], "level": e["level"], "page": e["page"], "uri": e["uri"]}
                out.append(
                    make_diff(
                        ctx,
                        analyzer=ANALYZER,
                        category="outline",
                        change_type=side,
                        severity="minor",
                        title=f"Outline entry {side}",
                        description=f"Bookmark '{e['title']}' {side}.",
                        before=pub if is_removed else None,
                        after=None if is_removed else pub,
                        b_page0=loc_page(e["page"], nb) if is_removed else None,
                        c_page0=None if is_removed else loc_page(e["page"], nc),
                        b_path=e["path"] if is_removed else None,
                        c_path=None if is_removed else e["path"],
                    )
                )
        return out

    # ======================================================================= forms
    def _collect_widgets(self, doc: Any, key: str) -> tuple[list[dict], list[dict]]:
        fields: list[dict] = []
        sigs: list[dict] = []
        fz = getattr(doc, "fitz", None)
        n = _safe(lambda: fz.page_count, 0) or 0
        for p0 in range(n):
            page = _safe(lambda p0=p0: fz[p0])
            if page is None:
                continue
            widgets = _safe(lambda page=page: list(page.widgets()), []) or []
            for w in widgets:
                try:
                    ftype = _safe(lambda w=w: int(w.field_type), -1)
                    rec = {
                        "name": str(_safe(lambda w=w: w.field_name, "") or ""),
                        "type": str(_safe(lambda w=w: w.field_type_string, "") or ""),
                        "value": _txt(_safe(lambda w=w: w.field_value)),
                        "flags": _safe(lambda w=w: int(w.field_flags), 0),
                        "label": _txt(_safe(lambda w=w: w.field_label)),
                        "maxlen": _safe(lambda w=w: int(w.text_maxlen), 0),
                        "choices": _txt(_safe(lambda w=w: w.choice_values)),
                        "states": _txt(_safe(lambda w=w: w.button_states())),
                        "on_state": _txt(_safe(lambda w=w: w.on_state())),
                        "scripts": {
                            k: _txt(_safe(lambda w=w, k=k: getattr(w, k)))
                            for k in ("script", "script_stroke", "script_format", "script_change", "script_calc",
                                      "script_blur", "script_focus")
                            if _safe(lambda w=w, k=k: getattr(w, k))
                        },
                        "page0": p0,
                        "rect": _display_rect(page, w.rect),
                    }
                except Exception:  # noqa: BLE001
                    continue
                (sigs if ftype == _SIG_WIDGET_TYPE else fields).append(rec)
        for lst in (fields, sigs):
            occ: dict[str, int] = defaultdict(int)
            for rec in sorted(lst, key=lambda r: (r["page0"], r["rect"] or (0.0, 0.0, 0.0, 0.0))):
                occ[rec["name"]] += 1
                rec["key"] = (rec["name"], occ[rec["name"]])
        self._widget_index[key] = {s["name"]: s for s in sigs}
        return fields, sigs

    def _forms(self, ctx: AnalyzerContext) -> list[Difference]:
        out: list[Difference] = []
        fb, _sb = self._collect_widgets(ctx.baseline, "baseline")
        fc, _sc = self._collect_widgets(ctx.candidate, "candidate")
        tol = float(ctx.options.position_tolerance)
        b2c, c2b = _page_maps(ctx)

        ab, ac = _acroform_props(ctx.baseline), _acroform_props(ctx.candidate)
        if ab != ac and (ab or ac):
            changed = sorted(k for k in set(ab) | set(ac) if ab.get(k) != ac.get(k))
            out.append(
                make_diff(
                    ctx,
                    analyzer=ANALYZER,
                    category="forms",
                    change_type="added" if not ab else "removed" if not ac else "modified",
                    severity="minor",
                    title="AcroForm dictionary changed",
                    description="Changed: " + ", ".join(changed),
                    before=ab or None,
                    after=ac or None,
                    details={"changed": changed},
                    b_path="AcroForm",
                    c_path="AcroForm",
                )
            )

        if not fb and not fc:
            return out
        # "mpage": page index in candidate numbering (baseline pages mapped through the alignment)
        for r in fb:
            r["mpage"] = b2c.get(r["page0"], -1)
        for r in fc:
            r["mpage"] = r["page0"]
        pairs, removed, added = _match(
            fb, fc, [lambda r: r["key"], lambda r: (r["type"], r["mpage"], _rkey(r["rect"]))]
        )
        for a, b, _p in pairs:
            loc = dict(
                b_page0=a["page0"],
                b_bbox=a["rect"],
                c_page0=b["page0"],
                c_bbox=b["rect"],
                b_path=f"AcroForm/{a['name']}",
                c_path=f"AcroForm/{b['name']}",
            )
            if a["name"] != b["name"]:
                out.append(
                    make_diff(
                        ctx,
                        analyzer=ANALYZER,
                        category="forms",
                        change_type="modified",
                        severity="major",
                        title="Form field renamed",
                        description=f"Field '{a['name']}' renamed to '{b['name']}'.",
                        before=a["name"],
                        after=b["name"],
                        **loc,
                    )
                )
            if a["value"] != b["value"]:
                out.append(
                    make_diff(
                        ctx,
                        analyzer=ANALYZER,
                        category="forms",
                        change_type="modified",
                        severity="critical",
                        title="Form field value changed",
                        description=f"Value of field '{b['name']}' changed from {str(a['value'])[:80]!r} "
                        f"to {str(b['value'])[:80]!r}.",
                        before=a["value"],
                        after=b["value"],
                        details={"field": b["name"], "type": b["type"]},
                        **loc,
                    )
                )
            structural = _changed_fields(a, b, ("type", "flags", "choices", "states", "maxlen", "scripts", "on_state"))
            if structural:
                out.append(
                    make_diff(
                        ctx,
                        analyzer=ANALYZER,
                        category="forms",
                        change_type="modified",
                        severity="major",
                        title="Form field definition changed",
                        description=f"Field '{b['name']}': " + ", ".join(sorted(structural)) + " changed.",
                        before={k: v[0] for k, v in structural.items()},
                        after={k: v[1] for k, v in structural.items()},
                        details={"field": b["name"], "flags_before": a["flags"], "flags_after": b["flags"]},
                        **loc,
                    )
                )
            if a["label"] != b["label"]:
                out.append(
                    make_diff(
                        ctx,
                        analyzer=ANALYZER,
                        category="forms",
                        change_type="modified",
                        severity="minor",
                        title="Form field tooltip/label changed",
                        before=a["label"],
                        after=b["label"],
                        details={"field": b["name"]},
                        **loc,
                    )
                )
            page_moved = b2c.get(a["page0"], a["page0"]) != b["page0"]
            if page_moved or _moved_on(_safe(lambda a=a: ctx.baseline.fitz[a["page0"]]),
                                     _safe(lambda b=b: ctx.candidate.fitz[b["page0"]]),
                                     a["rect"], b["rect"], tol):
                out.append(
                    make_diff(
                        ctx,
                        analyzer=ANALYZER,
                        category="forms",
                        change_type="moved",
                        severity="minor",
                        title="Form field moved",
                        description=f"Field '{b['name']}' widget moved"
                        + (f" from page {a['page0'] + 1} to page {b['page0'] + 1}." if page_moved else "."),
                        before={"page": a["page0"] + 1, "rect": a["rect"]},
                        after={"page": b["page0"] + 1, "rect": b["rect"]},
                        details={"field": b["name"], **_dxdy(a["rect"], b["rect"])},
                        **loc,
                    )
                )
        for a in removed:
            out.append(
                make_diff(
                    ctx,
                    analyzer=ANALYZER,
                    category="forms",
                    change_type="removed",
                    severity="major",
                    title="Form field removed",
                    description=f"Field '{a['name']}' ({a['type']}) removed.",
                    before=_field_public(a),
                    b_page0=a["page0"],
                    b_bbox=a["rect"],
                    c_page0=b2c.get(a["page0"]),
                    b_path=f"AcroForm/{a['name']}",
                )
            )
        for b in added:
            out.append(
                make_diff(
                    ctx,
                    analyzer=ANALYZER,
                    category="forms",
                    change_type="added",
                    severity="major",
                    title="Form field added",
                    description=f"Field '{b['name']}' ({b['type']}) added.",
                    after=_field_public(b),
                    b_page0=c2b.get(b["page0"]),
                    c_page0=b["page0"],
                    c_bbox=b["rect"],
                    c_path=f"AcroForm/{b['name']}",
                )
            )
        return out

    # ======================================================================= XFA
    def _xfa(self, ctx: AnalyzerContext) -> list[Difference]:
        xb, xc = _xfa_parts(ctx.baseline), _xfa_parts(ctx.candidate)
        if xb is None and xc is None:
            return []
        out: list[Difference] = []
        if xb is None or xc is None:
            added = xc is not None
            parts = xc if added else xb
            summary = {name: {"sha256": _sha(data), "size": len(data)} for name, data in (parts or {}).items()}
            out.append(
                make_diff(
                    ctx,
                    analyzer=ANALYZER,
                    category="forms",
                    change_type="added" if added else "removed",
                    severity="major",
                    title="XFA form " + ("added" if added else "removed"),
                    description="XFA forms can render content that differs from the static PDF page content.",
                    before=None if added else summary,
                    after=summary if added else None,
                    details={"sha256": _sha(b"".join((parts or {}).values()))},
                    b_path=None if added else "AcroForm/XFA",
                    c_path="AcroForm/XFA" if added else None,
                )
            )
            return out
        hb = {k: _sha(v) for k, v in xb.items()}
        hc = {k: _sha(v) for k, v in xc.items()}
        if hb == hc:
            return out
        changed = sorted(k for k in set(hb) | set(hc) if hb.get(k) != hc.get(k))
        data_parts = [k for k in changed if "dataset" in k.lower()]
        details: dict[str, Any] = {
            "changed_parts": changed,
            "baseline_hashes": hb,
            "candidate_hashes": hc,
            "baseline_sha256": _sha(b"".join(xb.values())),
            "candidate_sha256": _sha(b"".join(xc.values())),
        }
        for part in changed[:3]:
            if part in xb and part in xc:
                lines = list(
                    difflib.unified_diff(
                        xb[part].decode("utf-8", errors="replace").splitlines(),
                        xc[part].decode("utf-8", errors="replace").splitlines(),
                        fromfile=f"baseline/{part}",
                        tofile=f"candidate/{part}",
                        lineterm="",
                        n=1,
                    )
                )
                details[f"diff_{part}"] = "\n".join(lines[:200]) + ("\n... (truncated)" if len(lines) > 200 else "")
        out.append(
            make_diff(
                ctx,
                analyzer=ANALYZER,
                category="forms",
                change_type="modified",
                severity="critical" if data_parts else "major",
                title="XFA form data changed" if data_parts else "XFA form definition changed",
                description="Changed XFA packets: " + ", ".join(changed),
                before={k: hb.get(k) for k in changed},
                after={k: hc.get(k) for k in changed},
                details=details,
                b_path="AcroForm/XFA",
                c_path="AcroForm/XFA",
            )
        )
        return out

    # ======================================================================= signatures
    def _signatures(self, ctx: AnalyzerContext) -> list[Difference]:
        if "baseline" not in self._widget_index:
            _safe(lambda: self._collect_widgets(ctx.baseline, "baseline"))
        if "candidate" not in self._widget_index:
            _safe(lambda: self._collect_widgets(ctx.candidate, "candidate"))
        sb = _collect_signatures(ctx.baseline, self._widget_index.get("baseline", {}))
        sc = _collect_signatures(ctx.candidate, self._widget_index.get("candidate", {}))
        out: list[Difference] = []
        if not sb and not sc:
            return out
        compare_keys = (
            "signed", "filter", "subfilter", "signing_time", "signer", "reason", "location", "contact",
            "contents_sha256", "byterange",
        )
        pairs, removed, added = _match(
            sb, sc, [lambda r: r["name"], lambda r: r.get("contents_sha256")]
        )

        def loc_for(rec: dict, side: str) -> dict[str, Any]:
            if not rec:
                return {}
            if side == "b":
                return {"b_page0": rec.get("page0"), "b_bbox": rec.get("rect"), "b_path": f"AcroForm/{rec['name']}"}
            return {"c_page0": rec.get("page0"), "c_bbox": rec.get("rect"), "c_path": f"AcroForm/{rec['name']}"}

        for a, b, _p in pairs:
            changed = _changed_fields(a, b, compare_keys)
            if not changed:
                continue
            if "signed" in changed:
                title = "Signature applied to field" if b.get("signed") else "Signature removed from field"
            else:
                title = "Digital signature changed"
            out.append(
                make_diff(
                    ctx,
                    analyzer=ANALYZER,
                    category="signatures",
                    change_type="modified",
                    severity="critical",
                    title=title,
                    description=f"Signature field '{b['name']}': " + ", ".join(sorted(changed)) + " changed.",
                    before={k: v[0] for k, v in changed.items()},
                    after={k: v[1] for k, v in changed.items()},
                    details={"baseline": _sig_public(a), "candidate": _sig_public(b)},
                    **loc_for(a, "b"),
                    **loc_for(b, "c"),
                )
            )
        for a in removed:
            out.append(
                make_diff(
                    ctx,
                    analyzer=ANALYZER,
                    category="signatures",
                    change_type="removed",
                    severity="critical" if a.get("signed") else "major",
                    title="Signature removed" if a.get("signed") else "Unsigned signature field removed",
                    description=f"Signature field '{a['name']}' is not present in the candidate.",
                    before=_sig_public(a),
                    **loc_for(a, "b"),
                )
            )
        for b in added:
            out.append(
                make_diff(
                    ctx,
                    analyzer=ANALYZER,
                    category="signatures",
                    change_type="added",
                    severity="critical" if b.get("signed") else "major",
                    title="Signature added" if b.get("signed") else "Unsigned signature field added",
                    description=f"Signature field '{b['name']}' only exists in the candidate.",
                    after=_sig_public(b),
                    **loc_for(b, "c"),
                )
            )

        # ---- ByteRange coverage: was the document modified after the last signature?
        cov_b = _coverage_status(sb, len(ctx.baseline.raw or b""))
        cov_c = _coverage_status(sc, len(ctx.candidate.raw or b""))
        for side, cov, other, recs in (("baseline", cov_b, cov_c, sb), ("candidate", cov_c, cov_b, sc)):
            if cov is None or cov["covers_whole_file"]:
                continue
            if (
                side == "baseline"
                and other is not None
                and not other["covers_whole_file"]
                and other["uncovered_bytes"] == cov["uncovered_bytes"]
            ):
                continue  # identical condition on both sides: reported once, on the candidate side
            last = cov["last_signature"]
            rec = next((r for r in recs if r["name"] == last), None) or {}
            is_b = side == "baseline"
            out.append(
                make_diff(
                    ctx,
                    analyzer=ANALYZER,
                    category="signatures",
                    change_type="anomaly",
                    severity="critical",
                    title="Document modified after signing",
                    description=f"In the {side}, the most recent signature ('{last}') covers bytes up to "
                    f"{cov['signed_end']:,} of {cov['file_size']:,}; {cov['uncovered_bytes']:,} byte(s) were "
                    "appended after signing and are not protected by any signature.",
                    before=cov_b,
                    after=cov_c,
                    details={"side": side},
                    **(loc_for(rec, "b") if is_b else loc_for(rec, "c")),
                )
            )
        for side, recs, other_recs in (("baseline", sb, sc), ("candidate", sc, sb)):
            for r in recs:
                issue = r.get("byterange_issue")
                if not issue:
                    continue
                same_other = any(o["name"] == r["name"] and o.get("byterange_issue") == issue for o in other_recs)
                if side == "baseline" and same_other:
                    continue
                is_b = side == "baseline"
                out.append(
                    make_diff(
                        ctx,
                        analyzer=ANALYZER,
                        category="signatures",
                        change_type="anomaly",
                        severity="critical",
                        title="Malformed signature ByteRange",
                        description=f"Signature '{r['name']}' in the {side}: {issue}.",
                        before=r.get("byterange") if is_b else None,
                        after=None if is_b else r.get("byterange"),
                        details={"side": side, "issue": issue},
                        **loc_for(r, "b" if is_b else "c"),
                    )
                )
        return out

    # ======================================================================= layers (OCGs)
    def _layers(self, ctx: AnalyzerContext) -> list[Difference]:
        lb, lc = _collect_ocgs(ctx.baseline), _collect_ocgs(ctx.candidate)
        out: list[Difference] = []
        if lb or lc:
            pairs, removed, added = _match(lb, lc, [lambda r: r["key"], lambda r: r["name"]])
            for a, b, _p in pairs:
                if a["on"] != b["on"]:
                    out.append(
                        make_diff(
                            ctx,
                            analyzer=ANALYZER,
                            category="layers",
                            change_type="modified",
                            severity="major",
                            title="Layer visibility changed",
                            description=f"Layer '{b['name']}' default visibility changed from "
                            f"{'ON' if a['on'] else 'OFF'} to {'ON' if b['on'] else 'OFF'}.",
                            before=a["on"],
                            after=b["on"],
                            details={"layer": b["name"]},
                            b_path=f"layers/{a['name']}",
                            c_path=f"layers/{b['name']}",
                        )
                    )
                other = _changed_fields(a, b, ("intent", "usage"))
                if other:
                    out.append(
                        make_diff(
                            ctx,
                            analyzer=ANALYZER,
                            category="layers",
                            change_type="modified",
                            severity="minor",
                            title="Layer properties changed",
                            description=f"Layer '{b['name']}': " + ", ".join(sorted(other)) + " changed.",
                            before={k: v[0] for k, v in other.items()},
                            after={k: v[1] for k, v in other.items()},
                            b_path=f"layers/{a['name']}",
                            c_path=f"layers/{b['name']}",
                        )
                    )
            for a in removed:
                out.append(
                    make_diff(
                        ctx,
                        analyzer=ANALYZER,
                        category="layers",
                        change_type="removed",
                        severity="major",
                        title="Layer removed",
                        description=f"Optional content group '{a['name']}' removed.",
                        before={k: a[k] for k in ("name", "on", "intent", "usage")},
                        b_path=f"layers/{a['name']}",
                    )
                )
            for b in added:
                hidden = not b["on"]
                out.append(
                    make_diff(
                        ctx,
                        analyzer=ANALYZER,
                        category="layers",
                        change_type="added",
                        severity="major",
                        title="Layer added" + (" (hidden by default)" if hidden else ""),
                        description=f"Optional content group '{b['name']}' added"
                        + ("; it is OFF by default and may hide content." if hidden else "."),
                        after={k: b[k] for k in ("name", "on", "intent", "usage")},
                        c_path=f"layers/{b['name']}",
                    )
                )
        cb, cc = _layer_configs(ctx.baseline), _layer_configs(ctx.candidate)
        if cb != cc and (cb or cc):
            out.append(
                make_diff(
                    ctx,
                    analyzer=ANALYZER,
                    category="layers",
                    change_type="modified" if cb and cc else ("added" if cc else "removed"),
                    severity="minor",
                    title="Layer configuration changed",
                    description="Optional-content configurations (/OCProperties /D, /Configs, UI states) differ.",
                    before=cb or None,
                    after=cc or None,
                    details={"changed": sorted(k for k in set(cb) | set(cc) if cb.get(k) != cc.get(k))},
                    b_path="layers/config",
                    c_path="layers/config",
                )
            )
        return out

    # ======================================================================= JavaScript / OpenAction
    def _javascript(self, ctx: AnalyzerContext) -> list[Difference]:
        jb, jc = _document_scripts(ctx.baseline), _document_scripts(ctx.candidate)
        out: list[Difference] = []
        for name in sorted(set(jb) | set(jc)):
            vb, vc = jb.get(name), jc.get(name)
            if vb == vc:
                continue
            change = "added" if vb is None else "removed" if vc is None else "modified"
            out.append(
                make_diff(
                    ctx,
                    analyzer=ANALYZER,
                    category="structure",
                    change_type=change,
                    severity="major",
                    title=f"Document action/JavaScript {change}",
                    description=f"Document-level action '{name}' {change}.",
                    before=vb,
                    after=vc,
                    b_path=f"/Root/{name}",
                    c_path=f"/Root/{name}",
                )
            )
        return out


# --------------------------------------------------------------------------- module helpers


def _field_public(rec: dict) -> dict:
    pub = {
        k: rec.get(k)
        for k in ("name", "type", "value", "flags", "label", "choices", "states", "maxlen", "scripts")
        if rec.get(k) not in (None, {}, [])
    }
    pub["page"] = rec["page0"] + 1
    pub["rect"] = rec.get("rect")
    return pub


def _acroform_props(doc: Any) -> dict[str, Any]:
    pike = getattr(doc, "pike", None)
    props: dict[str, Any] = {}
    if pike is None:
        fz = getattr(doc, "fitz", None)
        if fz is not None:
            if _safe(lambda: bool(fz.is_form_pdf), False):
                props["present"] = True
            flags = _safe(lambda: int(fz.get_sigflags()))
            if flags is not None and flags >= 0:
                props["SigFlags"] = flags
        return props
    try:
        acro = pike.Root.get("/AcroForm")
        if acro is None:
            return props
        props["present"] = True
        for key in ("/NeedAppearances", "/SigFlags", "/DA", "/Q"):
            v = _safe(lambda key=key: acro.get(key))
            if v is not None:
                pv = _safe(lambda v=v: bool(v) if key == "/NeedAppearances" else (int(v) if key in ("/SigFlags", "/Q") else str(v)))
                props[key.lstrip("/")] = pv if pv is not None else _txt(v)
        fields = _safe(lambda: acro.get("/Fields"))
        props["field_count"] = (_safe(lambda: len(fields), 0) or 0) if fields is not None else 0
        props["has_xfa"] = bool(_safe(lambda: acro.get("/XFA") is not None, False))
    except Exception:  # noqa: BLE001
        pass
    return props


def _xfa_parts(doc: Any) -> dict[str, bytes] | None:
    pike = getattr(doc, "pike", None)
    if pike is None:
        return None
    try:
        acro = pike.Root.get("/AcroForm")
        if acro is None:
            return None
        xfa = acro.get("/XFA")
        if xfa is None:
            return None
        if _is_stream(xfa):
            return {"xdp": bytes(xfa.read_bytes())}
        if not _is_array(xfa):
            # Unexpected type (e.g. a string); still record its presence.
            return {"xfa": str(xfa).encode("utf-8", errors="replace")}
        parts: dict[str, bytes] = {}
        items = list(xfa)
        for i in range(0, len(items) - 1, 2):
            name = str(items[i])
            item = items[i + 1]
            try:
                data = bytes(item.read_bytes()) if _is_stream(item) else str(item).encode("utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                data = b""
            key, n = name, 2
            while key in parts:
                key = f"{name}#{n}"
                n += 1
            parts[key] = data
        return parts
    except Exception:  # noqa: BLE001
        return None


def _byterange_check(br: list[int] | None, raw_len: int) -> tuple[dict[str, Any], str | None]:
    if br is None:
        return {}, "missing /ByteRange"
    if len(br) != 4:
        return {}, f"unexpected /ByteRange length {len(br)}"
    a, b, c, d = br
    issue = None
    if a != 0:
        issue = "ByteRange does not start at offset 0"
    elif c < a + b:
        issue = "ByteRange segments overlap"
    elif c + d > raw_len:
        issue = "ByteRange extends beyond end of file"
    end = c + d
    return (
        {
            "signed_end": end,
            "gap": [a + b, c],
            "covers_whole_file": a == 0 and end == raw_len,
            "uncovered_bytes": max(0, raw_len - end),
        },
        issue,
    )


def _signature_from_value(v: Any, raw_len: int) -> dict[str, Any]:
    rec: dict[str, Any] = {"signed": True}
    for key, out_key in (
        ("/Filter", "filter"),
        ("/SubFilter", "subfilter"),
        ("/M", "signing_time"),
        ("/Name", "signer"),
        ("/Reason", "reason"),
        ("/Location", "location"),
        ("/ContactInfo", "contact"),
    ):
        val = _safe(lambda key=key: v.get(key))
        if val is not None:
            rec[out_key] = _txt(val)
    br = _safe(lambda: [int(x) for x in v.get("/ByteRange")])
    rec["byterange"] = br
    contents = _safe(lambda: bytes(v.get("/Contents")))
    if contents:
        stripped = contents.rstrip(b"\x00")
        rec["contents_sha256"] = _sha(stripped)
        rec["contents_length"] = len(stripped)
    cov, issue = _byterange_check(br, raw_len)
    rec.update(cov)
    if issue:
        rec["byterange_issue"] = issue
    refs = _safe(lambda: v.get("/Reference"))
    if refs is not None:
        rec["transform_methods"] = _safe(lambda: [str(r.get("/TransformMethod")) for r in refs])
    return rec


def _collect_signatures(doc: Any, widget_sigs: dict[str, dict]) -> list[dict]:
    raw = getattr(doc, "raw", b"") or b""
    out: list[dict] = []
    pike = getattr(doc, "pike", None)
    seen_names: set[str] = set()
    if pike is not None:
        fields = None
        try:
            acro = pike.Root.get("/AcroForm")
            fields = acro.get("/Fields") if acro is not None else None
        except Exception:  # noqa: BLE001
            fields = None
        if fields is not None:
            queue: list[tuple[Any, str, str | None, int]] = [
                (f, "", None, 0) for f in (_safe(lambda: list(fields), []) or [])
            ]
            visited: set = set()
            while queue:
                field, parent_name, inherited_ft, depth = queue.pop(0)
                if depth > 32:
                    continue
                try:
                    og = _safe(lambda field=field: tuple(field.objgen))
                    if og and og != (0, 0):
                        if og in visited:
                            continue
                        visited.add(og)
                    partial = field.get("/T")
                    name = parent_name
                    if partial is not None:
                        name = f"{parent_name}.{partial}" if parent_name else str(partial)
                    ft_obj = field.get("/FT")
                    ft = str(ft_obj) if ft_obj is not None else inherited_ft
                    kids = field.get("/Kids")
                    if kids is not None and any(_safe(lambda k=k: k.get("/T") is not None, False) for k in kids):
                        for k in kids:
                            queue.append((k, name, ft, depth + 1))
                        continue
                    if ft != "/Sig":
                        continue
                    rec: dict[str, Any] = {"name": name or f"signature#{len(out) + 1}", "signed": False}
                    v = field.get("/V")
                    if v is not None:
                        rec.update(_signature_from_value(v, len(raw)))
                    w = widget_sigs.get(rec["name"]) or (widget_sigs.get(str(partial)) if partial is not None else None)
                    if w:
                        rec["page0"] = w["page0"]
                        rec["rect"] = w["rect"]
                    seen_names.add(rec["name"])
                    out.append(rec)
                except Exception:  # noqa: BLE001
                    continue
    if pike is None or not out:
        # Fallback: raw /ByteRange scanning plus PyMuPDF signature widgets.
        ranges = [[int(g) for g in m.groups()] for m in _BYTERANGE_RE.finditer(raw)]
        ranges.sort(key=lambda r: r[2] + r[3])
        names = [n for n in widget_sigs if n not in seen_names]
        for i, br in enumerate(ranges):
            name = names[i] if i < len(names) else f"signature#{i + 1}"
            rec = {"name": name, "signed": True, "byterange": br, "source": "raw-scan"}
            cov, issue = _byterange_check(br, len(raw))
            rec.update(cov)
            if issue:
                rec["byterange_issue"] = issue
            w = widget_sigs.get(name)
            if w:
                rec["page0"], rec["rect"] = w["page0"], w["rect"]
            out.append(rec)
            seen_names.add(name)
        for name, w in widget_sigs.items():
            if name not in seen_names:
                out.append({"name": name, "signed": False, "page0": w["page0"], "rect": w["rect"]})
    return out


def _sig_public(rec: dict) -> dict:
    return {k: v for k, v in rec.items() if k not in ("rect", "page0") and v is not None}


def _coverage_status(sigs: list[dict], raw_len: int) -> dict[str, Any] | None:
    signed = [s for s in sigs if s.get("signed") and s.get("signed_end") is not None]
    if not signed or raw_len <= 0:
        return None
    last = max(signed, key=lambda s: s["signed_end"])
    br = last.get("byterange") or [None]
    return {
        "file_size": raw_len,
        "signature_count": len(signed),
        "last_signature": last["name"],
        "signed_end": last["signed_end"],
        "uncovered_bytes": max(0, raw_len - last["signed_end"]),
        "covers_whole_file": last["signed_end"] == raw_len and br[0] == 0,
        "per_signature": {s["name"]: bool(s.get("covers_whole_file")) for s in signed},
    }


def _collect_ocgs(doc: Any) -> list[dict]:
    fz = getattr(doc, "fitz", None)
    if fz is None:
        return []
    ocgs = _safe(lambda: fz.get_ocgs(), {}) or {}
    out: list[dict] = []
    occ: dict[str, int] = defaultdict(int)
    for xref in sorted(ocgs):
        info = ocgs[xref] or {}
        name = str(info.get("name", "") or "")
        occ[name] += 1
        intent = info.get("intent")
        out.append(
            {
                "name": name,
                "key": (name, occ[name]),
                "on": bool(info.get("on", True)),
                "intent": sorted(str(i) for i in intent) if isinstance(intent, (list, tuple)) else _txt(intent),
                "usage": _txt(info.get("usage")),
            }
        )
    return out


def _layer_configs(doc: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    fz = getattr(doc, "fitz", None)
    if fz is not None:
        layers = _safe(lambda: fz.get_layers(), []) or []
        if layers:
            out["configs"] = [str(cfg.get("name", "")) for cfg in layers]
        ui = _safe(lambda: fz.layer_ui_configs(), []) or []
        if ui:
            out["ui"] = [
                {"text": str(u.get("text", "")), "on": bool(u.get("on")), "locked": bool(u.get("locked"))}
                for u in ui
            ]
    pike = getattr(doc, "pike", None)
    if pike is not None:
        try:
            ocp = pike.Root.get("/OCProperties")
            d = ocp.get("/D") if ocp is not None else None
            if d is not None:
                base = d.get("/BaseState")
                out["base_state"] = str(base) if base is not None else "/ON"
                for key in ("/ON", "/OFF", "/Locked"):
                    arr = d.get(key)
                    if arr is not None:
                        out[key.lstrip("/").lower()] = sorted(
                            str(_txt(_safe(lambda o=o: o.get("/Name"), "")) or "") for o in arr
                        )
        except Exception:  # noqa: BLE001
            pass
    return out


def _action_script(action: Any) -> str | None:
    try:
        js = action.get("/JS")
        if js is None:
            s = action.get("/S")
            if s is None:
                return None
            target = action.get("/URI") or action.get("/F") or action.get("/N") or ""
            return f"{s} {_txt(target)}".strip()
        if _is_stream(js):
            data = bytes(js.read_bytes())
            if data.startswith(b"\xfe\xff"):
                return data[2:].decode("utf-16-be", errors="replace")
            return data.decode("latin-1", errors="replace")
        return str(_txt(js))
    except Exception:  # noqa: BLE001
        return None


def _document_scripts(doc: Any) -> dict[str, str]:
    """Document-level actions: /OpenAction, catalog /AA and the /Names /JavaScript tree."""
    pike = getattr(doc, "pike", None)
    out: dict[str, str] = {}
    if pike is None:
        return out
    try:
        root = pike.Root
        oa = root.get("/OpenAction")
        if oa is not None and _safe(lambda: oa.get("/S")) is not None:
            s = _action_script(oa)
            if s:
                out["OpenAction"] = s[:2000]
        aa = root.get("/AA")
        if aa is not None:
            for k in list(aa.keys()):
                s = _action_script(aa[k])
                if s:
                    out[f"AA{k}"] = s[:2000]
        names = root.get("/Names")
        js_tree = names.get("/JavaScript") if names is not None else None
        if js_tree is not None:
            stack = [js_tree]
            guard = 0
            while stack and guard < 10000:
                guard += 1
                node = stack.pop()
                arr = node.get("/Names")
                if arr is not None:
                    items = list(arr)
                    for i in range(0, len(items) - 1, 2):
                        s = _action_script(items[i + 1])
                        if s is not None:
                            out[f"JavaScript/{_txt(items[i])}"] = s[:2000]
                kids = node.get("/Kids")
                if kids is not None:
                    stack.extend(list(kids))
    except Exception:  # noqa: BLE001
        pass
    return out
