"""Evidence snapshot generation.

For each Difference that carries a page + bbox on at least one side, crop the
same region from both documents' page renders, highlight the changed area and
store ``snap_{diff.id}_b.png`` (baseline) / ``snap_{diff.id}_a.png`` (candidate)
as artifacts.  File names are written into ``diff.evidence.snapshot_before`` /
``snapshot_after``.
"""
from __future__ import annotations

import logging
from typing import Any

import numpy as np
from PIL import Image, ImageDraw

from app.analyzers.base import AnalyzerContext, map_display_rect
from app.models.schema import BBox, Difference, Location

log = logging.getLogger(__name__)

PAD_PT = 24.0
MIN_W_PT = 120.0
MIN_H_PT = 60.0
MAX_WIDTH_PX = 900

# RGBA highlight colours by change type.
HIGHLIGHT: dict[str, tuple[int, int, int]] = {
    "removed": (220, 38, 38),
    "added": (22, 163, 74),
    "modified": (245, 158, 11),
    "moved": (37, 99, 235),
    "anomaly": (147, 51, 234),
}


def _bbox_tuple(b: Any) -> tuple[float, float, float, float] | None:
    if b is None:
        return None
    try:
        if isinstance(b, BBox):
            t = (float(b.x0), float(b.y0), float(b.x1), float(b.y1))
        elif isinstance(b, dict):
            t = (float(b["x0"]), float(b["y0"]), float(b["x1"]), float(b["y1"]))
        else:
            vals = list(b)
            if len(vals) != 4:
                return None
            t = tuple(float(v) for v in vals)  # type: ignore[assignment]
    except Exception:
        return None
    x0, y0, x1, y1 = t
    if any(v != v for v in t):  # NaN guard
        return None
    return (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))


def _loc_page0(loc: Location | None) -> int | None:
    if loc is None or loc.page is None:
        return None
    try:
        return int(loc.page) - 1
    except Exception:
        return None


def _map_page(ctx: AnalyzerContext, page0: int | None, from_side: str) -> int | None:
    """Map a 0-based page from one side to the aligned page on the other side."""
    if page0 is None:
        return None
    for row in ctx.alignment:
        if from_side == "baseline" and row.baseline_page == page0:
            return row.candidate_page
        if from_side == "candidate" and row.candidate_page == page0:
            return row.baseline_page
    return None


def _page_count(doc) -> int:
    try:
        return int(doc.info.page_count)
    except Exception:
        return len(doc.fitz)


def _borrow_region(ctx: AnalyzerContext, side: str, page0: int, b_page: int | None, c_page: int | None,
                   other: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    """Use the other side's box on this side's page, compensating for /Rotate differences."""
    try:
        if side == "before":
            src_doc, src_page, dst_doc = ctx.candidate, c_page, ctx.baseline
        else:
            src_doc, src_page, dst_doc = ctx.baseline, b_page, ctx.candidate
        if src_page is None:
            return other
        r = map_display_rect(src_doc.fitz[src_page], dst_doc.fitz[page0], other)
        return (float(r.x0), float(r.y0), float(r.x1), float(r.y1))
    except Exception:
        return other


def _page_size(doc, page0: int) -> tuple[float, float]:
    try:
        p = doc.info.pages[page0]
        if p.width > 0 and p.height > 0:
            return float(p.width), float(p.height)
    except Exception:
        pass
    r = doc.fitz[page0].rect
    return float(r.width), float(r.height)


def _crop_rect(region: tuple[float, float, float, float], pw: float, ph: float) -> tuple[float, float, float, float]:
    x0, y0, x1, y1 = region
    x0, y0, x1, y1 = x0 - PAD_PT, y0 - PAD_PT, x1 + PAD_PT, y1 + PAD_PT
    w, h = x1 - x0, y1 - y0
    if w < MIN_W_PT:
        cx = (x0 + x1) / 2
        x0, x1 = cx - MIN_W_PT / 2, cx + MIN_W_PT / 2
    if h < MIN_H_PT:
        cy = (y0 + y1) / 2
        y0, y1 = cy - MIN_H_PT / 2, cy + MIN_H_PT / 2
    # Shift into the page before clamping so the minimum size is kept where possible.
    if x0 < 0:
        x1 -= x0
        x0 = 0.0
    if y0 < 0:
        y1 -= y0
        y0 = 0.0
    if x1 > pw:
        x0 -= x1 - pw
        x1 = pw
    if y1 > ph:
        y0 -= y1 - ph
        y1 = ph
    return (max(0.0, x0), max(0.0, y0), min(pw, x1), min(ph, y1))


def _render_snapshot(
    ctx: AnalyzerContext,
    doc,
    page0: int,
    crop_pt: tuple[float, float, float, float],
    highlight_pt: tuple[float, float, float, float] | None,
    color: tuple[int, int, int],
    borrowed: bool,
) -> Image.Image | None:
    img = ctx.renderer.render(doc, page0, ctx.options.dpi, copy=False)
    if img is None:
        return None
    arr = np.asarray(img)
    if arr.ndim == 2:
        arr = np.stack([arr] * 3, axis=-1)
    elif arr.shape[2] == 4:
        arr = arr[:, :, :3]
    ih, iw = arr.shape[:2]
    pw, ph = _page_size(doc, page0)
    sx = iw / pw if pw > 0 else ctx.renderer.scale(ctx.options.dpi)
    sy = ih / ph if ph > 0 else ctx.renderer.scale(ctx.options.dpi)
    cx0 = int(max(0, min(iw - 1, round(crop_pt[0] * sx))))
    cy0 = int(max(0, min(ih - 1, round(crop_pt[1] * sy))))
    cx1 = int(max(cx0 + 1, min(iw, round(crop_pt[2] * sx))))
    cy1 = int(max(cy0 + 1, min(ih, round(crop_pt[3] * sy))))
    crop = Image.fromarray(np.ascontiguousarray(arr[cy0:cy1, cx0:cx1]).astype(np.uint8)).convert("RGBA")

    if highlight_pt is not None:
        overlay = Image.new("RGBA", crop.size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        hx0 = highlight_pt[0] * sx - cx0
        hy0 = highlight_pt[1] * sy - cy0
        hx1 = highlight_pt[2] * sx - cx0
        hy1 = highlight_pt[3] * sy - cy0
        # Make degenerate boxes (e.g. a zero-width insertion point) visible.
        if hx1 - hx0 < 3:
            hx0, hx1 = hx0 - 2, hx1 + 2
        if hy1 - hy0 < 3:
            hy0, hy1 = hy0 - 2, hy1 + 2
        width = max(2, int(round(sx)))
        fill_alpha = 30 if borrowed else 64
        outline_alpha = 150 if borrowed else 235
        draw.rectangle([hx0, hy0, hx1, hy1], fill=color + (fill_alpha,), outline=color + (outline_alpha,), width=width)
        crop = Image.alpha_composite(crop, overlay)

    crop = crop.convert("RGB")
    if crop.width > MAX_WIDTH_PX:
        ratio = MAX_WIDTH_PX / float(crop.width)
        crop = crop.resize((MAX_WIDTH_PX, max(1, int(round(crop.height * ratio)))), Image.LANCZOS)
    return crop


def _crop_overlay(ctx: AnalyzerContext, name: str, b_page: int, region: tuple[float, float, float, float], diff_id: str) -> str | None:
    """Crop a full-page overlay image (baseline pixel grid) around ``region``; returns the new artifact name."""
    if not ctx.artifacts.exists(name) or not (0 <= b_page < _page_count(ctx.baseline)):
        return None
    pw, ph = _page_size(ctx.baseline, b_page)
    crop_pt = _crop_rect(region, pw, ph)
    with Image.open(ctx.artifacts.path(name)) as im:
        im = im.convert("RGB")
        sx, sy = im.width / pw, im.height / ph
        box = (
            int(max(0, round(crop_pt[0] * sx))),
            int(max(0, round(crop_pt[1] * sy))),
            int(min(im.width, round(crop_pt[2] * sx))),
            int(min(im.height, round(crop_pt[3] * sy))),
        )
        if box[2] - box[0] < 2 or box[3] - box[1] < 2:
            return None
        crop = im.crop(box)
    if crop.width > MAX_WIDTH_PX:
        ratio = MAX_WIDTH_PX / float(crop.width)
        crop = crop.resize((MAX_WIDTH_PX, max(1, int(round(crop.height * ratio)))), Image.LANCZOS)
    return ctx.artifacts.save_png(f"snap_{diff_id}_d.png", crop)


def generate_snapshots(ctx: AnalyzerContext, diffs: list[Difference]) -> None:
    """Fill ``evidence.snapshot_before/after`` for located differences (in place)."""
    limit = max(0, int(getattr(ctx.options, "max_snapshots", 400) or 0))
    produced = 0
    capped = 0
    b_count = _page_count(ctx.baseline)
    c_count = _page_count(ctx.candidate)

    for diff in diffs:
        ev = diff.evidence
        if ev.snapshot_before or ev.snapshot_after:
            continue
        b_loc, c_loc = diff.baseline_location, diff.candidate_location
        b_bbox = _bbox_tuple(b_loc.bbox) if b_loc else None
        c_bbox = _bbox_tuple(c_loc.bbox) if c_loc else None
        b_page = _loc_page0(b_loc)
        c_page = _loc_page0(c_loc)
        if not ((b_page is not None and b_bbox) or (c_page is not None and c_bbox)):
            continue
        if produced >= limit:
            capped += 1
            continue
        # Resolve the missing page through the alignment when only one side is located.
        if b_page is None and c_page is not None and c_bbox is not None:
            b_page = _map_page(ctx, c_page, "candidate")
        if c_page is None and b_page is not None and b_bbox is not None:
            c_page = _map_page(ctx, b_page, "baseline")

        color = HIGHLIGHT.get(diff.change_type, HIGHLIGHT["modified"])
        made_any = False
        for side, doc, page0, own, other, count, suffix in (
            ("before", ctx.baseline, b_page, b_bbox, c_bbox, b_count, "b"),
            ("after", ctx.candidate, c_page, c_bbox, b_bbox, c_count, "a"),
        ):
            if page0 is None or not (0 <= page0 < count):
                continue
            region = own
            if region is None and other is not None:
                region = _borrow_region(ctx, side, page0, b_page, c_page, other)
            if region is None:
                continue
            try:
                pw, ph = _page_size(doc, page0)
                crop_pt = _crop_rect(region, pw, ph)
                img = _render_snapshot(ctx, doc, page0, crop_pt, region, color, borrowed=own is None)
                if img is None:
                    continue
                name = ctx.artifacts.save_png(f"snap_{diff.id}_{suffix}.png", img)
            except Exception as exc:
                log.warning("snapshot failed for %s (%s): %s", diff.id, side, exc)
                continue
            if side == "before":
                ev.snapshot_before = name
            else:
                ev.snapshot_after = name
            made_any = True
        # Crop full-page diff-mask overlays (VisualAnalyzer) down to the region.
        if ev.snapshot_diff and ev.snapshot_diff.startswith("diffmask_") and b_page is not None and (b_bbox or c_bbox):
            try:
                cropped = _crop_overlay(ctx, ev.snapshot_diff, b_page, b_bbox or c_bbox, diff.id)
                if cropped:
                    ev.snapshot_diff = cropped
                    made_any = True
            except Exception as exc:
                log.warning("diff overlay crop failed for %s: %s", diff.id, exc)
        if made_any:
            produced += 1

    if capped:
        msg = (
            f"Snapshot limit reached for comparison {ctx.comparison_id}: {produced} differences have snapshots, "
            f"{capped} more were skipped (max_snapshots={limit})"
        )
        log.warning(msg)
        ctx.warnings.append(msg)
