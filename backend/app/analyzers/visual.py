"""Visual (pixel-level) analyzer.

For every aligned page pair that exists in both documents, both pages are
rendered at ``options.dpi`` and compared with:

* SSIM (``skimage.metrics.structural_similarity`` with ``full=True``),
* absolute per-pixel colour delta (max RGB channel difference, so hue-only
  edits are caught) thresholded at ``options.pixel_threshold``,
* the SSIM map (< 0.9) as a secondary signal, used only while the page SSIM
  is below ``options.ssim_threshold`` (a page at/above that threshold only
  reports pixels whose delta exceeds ``pixel_threshold``).

Pages of different size are compared over their common top-left anchored
area (never stretched); very large pages are rendered under the renderer's
pixel budget at a reduced effective DPI.

The resulting change mask is cleaned with morphology, split into regions with
``cv2.findContours`` and nearby regions are merged.  Each region becomes one
``visual`` Difference whose bounding boxes are expressed in PDF points (display
space) on both sides.  A colourised heatmap and a diff-mask overlay are written
as artifacts and referenced from ``PageVisual`` / ``Evidence.snapshot_diff``.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass

import cv2
import numpy as np
from PIL import Image

from app.analyzers.base import AnalyzerContext, BaseAnalyzer, make_diff
from app.models.schema import Difference, PageVisual

log = logging.getLogger(__name__)

# SSIM map values below this mark a pixel as structurally different.
SSIM_MAP_THRESHOLD = 0.9
# Pixels flagged *only* by the SSIM map must still differ by at least this
# many grey levels; this keeps SSIM's 7x7 window from smearing a change into
# perfectly identical neighbouring pixels.
SSIM_MIN_DELTA = 6
# Regions (bounding-box area in pixels, after morphology) below this are noise.
MIN_REGION_AREA_PX = 16
# Regions covering less than this fraction of the page are "minor".
TINY_REGION_FRACTION = 0.0005
# Maximum regions reported per page; the remainder is aggregated.
MAX_REGIONS_PER_PAGE = 150
# Above this many pixels SSIM is computed on a downscaled copy (memory/time).
SSIM_MAX_PIXELS = 4_000_000


@dataclass
class _Region:
    x0: int
    y0: int
    x1: int
    y1: int

    @property
    def area(self) -> int:
        return max(0, self.x1 - self.x0) * max(0, self.y1 - self.y0)

    def near(self, other: "_Region", gap: int) -> bool:
        return not (
            self.x1 + gap < other.x0
            or other.x1 + gap < self.x0
            or self.y1 + gap < other.y0
            or other.y1 + gap < self.y0
        )

    def merge(self, other: "_Region") -> "_Region":
        return _Region(
            min(self.x0, other.x0),
            min(self.y0, other.y0),
            max(self.x1, other.x1),
            max(self.y1, other.y1),
        )


def _to_gray(img: np.ndarray) -> np.ndarray:
    if img.ndim == 2:
        return img.astype(np.uint8, copy=False)
    if img.shape[2] == 4:
        img = img[:, :, :3]
    return cv2.cvtColor(np.ascontiguousarray(img, dtype=np.uint8), cv2.COLOR_RGB2GRAY)


def _ensure_rgb(img: np.ndarray) -> np.ndarray:
    if img.ndim == 2:
        return np.stack([img, img, img], axis=-1)
    if img.shape[2] == 4:
        return np.ascontiguousarray(img[:, :, :3])
    return img


def _ssim_full(a: np.ndarray, b: np.ndarray) -> tuple[float, np.ndarray, float]:
    """Return (mean ssim, float32 ssim map, map factor).

    For large pages SSIM is computed on a downscaled copy and the map is kept
    at that *reduced* resolution (``factor`` < 1, map pixel = full pixel *
    factor) instead of being blown back up to full size as float64.
    """
    from skimage.metrics import structural_similarity

    h, w = a.shape[:2]
    if min(h, w) < 7:
        # Too small for the default 7x7 window; fall back to a delta-based map.
        delta = cv2.absdiff(a, b).astype(np.float32)
        smap = 1.0 - delta / 255.0
        return float(smap.mean()), smap, 1.0
    factor = 1.0
    if h * w > SSIM_MAX_PIXELS:
        factor = math.sqrt(SSIM_MAX_PIXELS / float(h * w))
        size = (max(7, int(w * factor)), max(7, int(h * factor)))
        a_s = cv2.resize(a, size, interpolation=cv2.INTER_AREA)
        b_s = cv2.resize(b, size, interpolation=cv2.INTER_AREA)
        factor = size[0] / float(w)
    else:
        a_s, b_s = a, b
    score, smap = structural_similarity(a_s, b_s, full=True, data_range=255)
    return float(score), smap.astype(np.float32, copy=False), factor


def _ssim_low_mask(smap: np.ndarray, shape: tuple[int, int]) -> np.ndarray:
    """Boolean mask (full resolution) of pixels whose SSIM is below the map threshold."""
    low = (smap < SSIM_MAP_THRESHOLD).astype(np.uint8)
    h, w = shape
    if low.shape[:2] != (h, w):
        low = cv2.resize(low, (w, h), interpolation=cv2.INTER_NEAREST)
    return low.astype(bool)


def _region_ssim(smap: np.ndarray, factor: float, reg: "_Region") -> float:
    if factor == 1.0:
        sub = smap[reg.y0:reg.y1, reg.x0:reg.x1]
    else:
        y0, x0 = int(reg.y0 * factor), int(reg.x0 * factor)
        y1, x1 = max(y0 + 1, int(math.ceil(reg.y1 * factor))), max(x0 + 1, int(math.ceil(reg.x1 * factor)))
        sub = smap[y0:y1, x0:x1]
    return float(np.clip(sub.mean(), -1.0, 1.0)) if sub.size else 1.0


def _color_delta(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """Per-pixel maximum channel delta (uint8).  Catches hue-only changes that
    leave luminance untouched; always >= the grayscale delta."""
    d = cv2.absdiff(a, b)
    if d.ndim == 3:
        d = d.max(axis=2)
    return d


def _common_canvas(img_b: np.ndarray, img_c: np.ndarray) -> tuple[np.ndarray, np.ndarray, bool]:
    """Top-left anchored overlap of two renders made at the same scale.

    Pages of different size (crop box change, A4 vs Letter, rotation) are
    compared over the area they share instead of stretching one render onto
    the other, so candidate-side boxes keep pointing at the right content.
    """
    if img_b.shape[:2] == img_c.shape[:2]:
        return img_b, img_c, False
    h = min(img_b.shape[0], img_c.shape[0])
    w = min(img_b.shape[1], img_c.shape[1])
    return img_b[:h, :w], img_c[:h, :w], True


def _merge_regions(regions: list[_Region], gap: int) -> list[_Region]:
    """Merge boxes that overlap or lie within ``gap`` pixels until stable."""
    merged = list(regions)
    changed = True
    while changed and len(merged) > 1:
        changed = False
        merged.sort(key=lambda r: (r.y0, r.x0))
        out: list[_Region] = []
        for reg in merged:
            for i, existing in enumerate(out):
                if existing.near(reg, gap):
                    out[i] = existing.merge(reg)
                    changed = True
                    break
            else:
                out.append(reg)
        merged = out
    return merged


def _page_size_pt(doc, page0: int) -> tuple[float, float]:
    """Display-space page size in points (prefers DocumentInfo, falls back to fitz)."""
    try:
        pages = doc.info.pages
        if 0 <= page0 < len(pages):
            p = pages[page0]
            if p.width > 0 and p.height > 0:
                return float(p.width), float(p.height)
    except Exception:  # pragma: no cover - defensive
        pass
    rect = doc.fitz[page0].rect
    return float(rect.width), float(rect.height)


def _heatmap(base_gray: np.ndarray, diff: np.ndarray, mask: np.ndarray) -> np.ndarray:
    """JET-coloured normalised diff alpha-blended onto the grayscale baseline (RGB)."""
    dmax = int(diff.max()) if diff.size else 0
    if dmax > 0:
        norm_u8 = cv2.convertScaleAbs(diff, alpha=255.0 / dmax)
        norm_u8 = cv2.GaussianBlur(norm_u8, (0, 0), sigmaX=1.5)
    else:
        norm_u8 = np.zeros_like(diff, np.uint8)
    color_u8 = cv2.applyColorMap(norm_u8, cv2.COLORMAP_JET)  # BGR
    h = base_gray.shape[0]
    out = np.empty(base_gray.shape + (3,), dtype=np.uint8)
    # Blend in row bands so float temporaries stay small on large pages.
    band = 512
    for y0 in range(0, h, band):
        y1 = min(h, y0 + band)
        n = norm_u8[y0:y1].astype(np.float32)
        color = color_u8[y0:y1, :, ::-1].astype(np.float32)
        # Fade the baseline slightly so colour stands out; stronger alpha where it differs.
        base = base_gray[y0:y1].astype(np.float32)[..., None] * 0.85 + 255.0 * 0.15
        alpha = np.clip(n / 255.0 * 1.6, 0.0, 0.8)
        alpha = np.maximum(alpha, mask[y0:y1].astype(np.float32) * 0.55)[..., None]
        out[y0:y1] = np.clip(base * (1.0 - alpha) + color * alpha, 0, 255).astype(np.uint8)
    return out


def _mask_overlay(cand_rgb: np.ndarray, mask: np.ndarray, regions: list[_Region], thickness: int) -> np.ndarray:
    """Candidate render with changed pixels tinted red and region boxes outlined."""
    out_u8 = np.array(cand_rgb, dtype=np.uint8, copy=True, order="C")
    red = np.array([230, 30, 60], dtype=np.float32)
    m = mask.astype(bool, copy=False)
    out_u8[m] = np.clip(out_u8[m].astype(np.float32) * 0.35 + red * 0.65, 0, 255).astype(np.uint8)
    for reg in regions:
        cv2.rectangle(out_u8, (reg.x0, reg.y0), (max(reg.x0, reg.x1 - 1), max(reg.y0, reg.y1 - 1)), (255, 140, 0), thickness)
    return out_u8


class VisualAnalyzer(BaseAnalyzer):
    name = "visual"

    def analyze(self, ctx: AnalyzerContext) -> list[Difference]:
        diffs: list[Difference] = []
        pairs = ctx.matched_pairs()
        ssims: list[float] = []
        ratios: list[float] = []
        if not pairs:
            ctx.metrics["visual_similarity"] = 0.0
            return diffs

        total = len(pairs)
        for idx, (b0, c0, _row) in enumerate(pairs):
            ctx.progress(idx / total, f"Visual comparison page {b0 + 1} vs {c0 + 1}")
            try:
                page_diffs, pv = self._compare_pair(ctx, b0, c0)
            except Exception as exc:  # one bad page must not kill the analyzer
                log.exception("visual comparison failed for pages %s/%s", b0, c0)
                ctx.warnings.append(f"Visual comparison failed for baseline page {b0 + 1} / candidate page {c0 + 1}: {exc}")
                continue
            diffs.extend(page_diffs)
            ctx.page_visuals.append(pv)
            ssims.append(pv.ssim)
            ratios.append(pv.pixel_diff_ratio)
        ctx.progress(1.0, "Visual comparison done")

        ctx.metrics["visual_similarity"] = float(np.mean(ssims)) if ssims else 0.0
        if ratios:
            ctx.metrics["pixel_diff_ratio"] = float(np.mean(ratios))
        return diffs

    # ------------------------------------------------------------------ helpers
    def _compare_pair(self, ctx: AnalyzerContext, b0: int, c0: int) -> tuple[list[Difference], PageVisual]:
        opts = ctx.options
        req_dpi = int(min(300, max(72, opts.dpi)))
        # Both pages must share one pixel grid: use the lower of the two
        # effective DPIs (the renderer caps very large pages to a pixel budget).
        dpi = min(
            ctx.renderer.effective_dpi(ctx.baseline, b0, req_dpi),
            ctx.renderer.effective_dpi(ctx.candidate, c0, req_dpi),
        )
        scale = dpi / 72.0
        # Shared read-only cached renders: no per-call copies.
        full_b = _ensure_rgb(ctx.renderer.render(ctx.baseline, b0, dpi, copy=False))
        full_c = _ensure_rgb(ctx.renderer.render(ctx.candidate, c0, dpi, copy=False))

        img_b, img_c, cropped = _common_canvas(full_b, full_c)
        if cropped:
            ctx.warnings.append(
                f"Visual: candidate page {c0 + 1} ({full_c.shape[1]}x{full_c.shape[0]}px) and baseline page "
                f"{b0 + 1} ({full_b.shape[1]}x{full_b.shape[0]}px) differ in size; pixels were compared over the "
                f"overlapping top-left {img_b.shape[1]}x{img_b.shape[0]}px area"
            )

        if not cropped and np.array_equal(img_b, img_c):
            return [], PageVisual(baseline_page=b0, candidate_page=c0, ssim=1.0, pixel_diff_ratio=0.0, heatmap=None, diff_regions=0)

        gray_b = _to_gray(img_b)
        gray_c = _to_gray(img_c)
        score, smap, smap_factor = _ssim_full(gray_b, gray_c)
        # Colour-aware delta (max channel difference) so hue-only edits count.
        diff = _color_delta(img_b, img_c)
        thr = int(max(0, min(255, opts.pixel_threshold)))
        hard_mask = diff > thr
        ssim_gate = float(opts.ssim_threshold)
        use_ssim_map = score < ssim_gate
        if use_ssim_map:
            raw_mask = hard_mask | (_ssim_low_mask(smap, gray_b.shape) & (diff >= SSIM_MIN_DELTA))
        else:
            # Page SSIM at/above options.ssim_threshold: only pixels whose delta
            # exceeds options.pixel_threshold count as changes.
            raw_mask = hard_mask
        del hard_mask
        h, w = gray_b.shape
        changed_px = int(np.count_nonzero(raw_mask))
        ratio = changed_px / float(h * w) if h * w else 0.0

        if changed_px == 0:
            return [], PageVisual(baseline_page=b0, candidate_page=c0, ssim=float(min(1.0, score)), pixel_diff_ratio=0.0, heatmap=None, diff_regions=0)

        # Morphology: close small gaps (glyph strokes) then dilate to join a word/line.
        k = max(3, int(round(scale * 2)) | 1)
        mask_u8 = raw_mask.astype(np.uint8) * 255
        mask_u8 = cv2.morphologyEx(mask_u8, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (k, k)))
        mask_u8 = cv2.dilate(mask_u8, cv2.getStructuringElement(cv2.MORPH_RECT, (k, k)), iterations=1)
        contours, _ = cv2.findContours(mask_u8, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        del mask_u8
        regions: list[_Region] = []
        for cnt in contours:
            x, y, cw, ch = cv2.boundingRect(cnt)
            if cw * ch < MIN_REGION_AREA_PX:
                continue
            regions.append(_Region(x, y, x + cw, y + ch))
        gap = max(2, int(round(6 * scale)))  # ~6pt merge distance
        regions = _merge_regions(regions, gap)
        regions.sort(key=lambda r: (r.y0, r.x0))

        dropped = 0
        if len(regions) > MAX_REGIONS_PER_PAGE:
            regions.sort(key=lambda r: r.area, reverse=True)
            dropped = len(regions) - MAX_REGIONS_PER_PAGE
            regions = sorted(regions[:MAX_REGIONS_PER_PAGE], key=lambda r: (r.y0, r.x0))
            ctx.warnings.append(
                f"Visual: page {b0 + 1}/{c0 + 1} has {dropped + MAX_REGIONS_PER_PAGE} change regions; "
                f"only the {MAX_REGIONS_PER_PAGE} largest are itemised"
            )

        # Artifacts
        heat_name = None
        overlay_name = None
        try:
            heat = _heatmap(gray_b, diff, raw_mask)
            heat_name = ctx.artifacts.save_png(f"heatmap_{ctx.comparison_id}_{b0}_{c0}.png", Image.fromarray(heat))
            del heat
        except Exception as exc:
            ctx.warnings.append(f"Visual: failed to save heatmap for page {b0 + 1}/{c0 + 1}: {exc}")
        try:
            thickness = max(1, int(round(scale)))
            overlay = _mask_overlay(img_c, raw_mask, regions, thickness)
            overlay_name = ctx.artifacts.save_png(f"diffmask_{ctx.comparison_id}_{b0}_{c0}.png", Image.fromarray(overlay))
            del overlay
        except Exception as exc:
            ctx.warnings.append(f"Visual: failed to save diff mask for page {b0 + 1}/{c0 + 1}: {exc}")

        # Pixel -> point conversion (display space).  Both renders share one
        # scale and a top-left anchored grid, so each side uses its own
        # px-per-point ratio and the boxes land on the same content.
        bw_pt, bh_pt = _page_size_pt(ctx.baseline, b0)
        cw_pt, ch_pt = _page_size_pt(ctx.candidate, c0)
        bsx = bw_pt / float(full_b.shape[1]) if full_b.shape[1] else 1.0 / scale
        bsy = bh_pt / float(full_b.shape[0]) if full_b.shape[0] else 1.0 / scale
        csx = cw_pt / float(full_c.shape[1]) if full_c.shape[1] else 1.0 / scale
        csy = ch_pt / float(full_c.shape[0]) if full_c.shape[0] else 1.0 / scale

        page_px = float(h * w)
        diffs: list[Difference] = []
        for reg in regions:
            sub_mask = raw_mask[reg.y0:reg.y1, reg.x0:reg.x1]
            sub_px = int(np.count_nonzero(sub_mask))
            if sub_px == 0:
                continue
            sub_diff = diff[reg.y0:reg.y1, reg.x0:reg.x1]
            region_ssim = _region_ssim(smap, smap_factor, reg)
            mean_b = float(gray_b[reg.y0:reg.y1, reg.x0:reg.x1].mean())
            mean_c = float(gray_c[reg.y0:reg.y1, reg.x0:reg.x1].mean())
            rgb_b = [int(round(v / 8.0) * 8) for v in img_b[reg.y0:reg.y1, reg.x0:reg.x1].reshape(-1, 3).mean(axis=0)]
            rgb_c = [int(round(v / 8.0) * 8) for v in img_c[reg.y0:reg.y1, reg.x0:reg.x1].reshape(-1, 3).mean(axis=0)]
            frac = reg.area / page_px
            severity = "minor" if frac < TINY_REGION_FRACTION else "major"
            b_bbox = (reg.x0 * bsx, reg.y0 * bsy, reg.x1 * bsx, reg.y1 * bsy)
            c_bbox = (reg.x0 * csx, reg.y0 * csy, reg.x1 * csx, reg.y1 * csy)
            ink_b = float(np.count_nonzero(gray_b[reg.y0:reg.y1, reg.x0:reg.x1] < 128)) / max(1, reg.area)
            ink_c = float(np.count_nonzero(gray_c[reg.y0:reg.y1, reg.x0:reg.x1] < 128)) / max(1, reg.area)
            # Coarse, location-light descriptors so equal changes across candidates share a signature.
            grid = 8.0
            snapped = [round(v / grid) * grid for v in b_bbox]
            before = {"region_pt": snapped, "mean_luma": int(round(mean_b / 8.0) * 8), "mean_rgb": rgb_b, "ink_coverage": round(ink_b, 2)}
            after = {"region_pt": snapped, "mean_luma": int(round(mean_c / 8.0) * 8), "mean_rgb": rgb_c, "ink_coverage": round(ink_c, 2)}
            width_pt = b_bbox[2] - b_bbox[0]
            height_pt = b_bbox[3] - b_bbox[1]
            d = make_diff(
                ctx,
                analyzer=self.name,
                category="visual",
                change_type="modified",
                severity=severity,
                title=f"Visual change on page {b0 + 1}",
                description=(
                    f"Pixel region of {width_pt:.1f}x{height_pt:.1f} pt differs "
                    f"({sub_px} changed px, region SSIM {region_ssim:.3f}, max delta {int(sub_diff.max())})."
                ),
                before=before,
                after=after,
                details={
                    "dpi": dpi,
                    "requested_dpi": req_dpi,
                    "bbox_px": [reg.x0, reg.y0, reg.x1, reg.y1],
                    "changed_pixels": sub_px,
                    "region_area_px": reg.area,
                    "page_fraction": round(frac, 6),
                    "region_ssim": round(region_ssim, 4),
                    "mean_delta": round(float(sub_diff[sub_mask].mean()), 2),
                    "max_delta": int(sub_diff.max()),
                    "page_ssim": round(score, 5),
                    "page_pixel_diff_ratio": round(ratio, 6),
                    "ssim_map_used": use_ssim_map,
                    "candidate_resized": False,
                    "size_mismatch": cropped,
                    "heatmap": heat_name,
                },
                b_page0=b0,
                b_bbox=b_bbox,
                c_page0=c0,
                c_bbox=c_bbox,
                confidence=1.0 if int(sub_diff.max()) > thr else 0.8,
            )
            if overlay_name:
                d.evidence.snapshot_diff = overlay_name
            diffs.append(d)

        pv = PageVisual(
            baseline_page=b0,
            candidate_page=c0,
            ssim=float(max(-1.0, min(1.0, score))),
            pixel_diff_ratio=float(ratio),
            heatmap=heat_name,
            diff_regions=len(diffs),
        )
        return diffs, pv
