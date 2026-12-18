"""Page alignment between a baseline and a candidate document.

Why this matters
----------------
Every per-page analyzer (text, typography, visual, assets, ...) compares
*aligned* page pairs.  If a candidate has one extra page inserted at position
3, a naive index-by-index comparison would report every page after it as
completely different.  Alignment turns that into exactly one "inserted" row and
keeps all other pages paired with their true counterparts.

Algorithm
---------
1. **Fingerprint** every page once (cached on the LoadedDocument, so the
   baseline is fingerprinted once per job even with many candidates):

   * normalized text tokens (NFKC, case-folded, ``\\w+`` tokens);
   * word 3-gram *shingles* (order-sensitive) and a token *bag* (multiset,
     order-insensitive -- robust for pages with very little text);
   * a 32x32 grayscale thumbnail (zero-mean / unit-norm vector) for pages
     without text (scans, figures, blank pages);
   * an exact digest of the text and of a ~192 px render, used to decide
     whether a page pair is truly unchanged.

2. **Pairwise similarity** ``S[i, j]`` in [0, 1]:

   * both pages have text -> ``0.8 * text + 0.2 * thumb`` where
     ``text = 0.5 * Jaccard(shingles) + 0.5 * Jaccard(bag)``;
   * neither has text      -> ``thumb``  (normalized cross-correlation of
     thumbnails, damped by mean-brightness difference and aspect ratio);
   * only one has text     -> ``0.5 * thumb`` (e.g. scanned vs. born-digital);
   * if text digest and render digest are both identical -> exactly ``1.0``;
     otherwise the score is capped at ``0.998`` so the row is "modified".

3. **Global alignment** (Needleman-Wunsch, maximizing score) where aligning
   pages *i* and *j* scores ``S[i, j] - TAU`` and a gap (insert/delete) scores
   ``0``.  Consequences, by construction:

   * a pair with ``S < TAU`` (~0.15) is never chosen, because replacing it by
     a delete + an insert scores higher -> dissimilar pages are reported as
     deleted + inserted instead of being force-matched;
   * a single inserted page yields exactly one "inserted" row: shifting the
     rest of the alignment would trade identical pairs (score ``1 - TAU``) for
     dissimilar ones;
   * because a gap is free the number of gaps is irrelevant, only the quality
     of the chosen pairs counts; ties are broken toward the diagonal.

   The row recurrence is vectorized with numpy: with zero gap cost the
   horizontal move is a running maximum (``np.maximum.accumulate``), so the DP
   is O(n*m) in C rather than Python.  For very large documents the
   similarity matrix is only evaluated inside a diagonal band (cells outside
   the band are forbidden as pairs, gaps remain allowed).

4. **Post-processing**: rows are classified (``match`` if S >= 0.999,
   otherwise ``modified``), and every run of consecutive gaps is emitted with
   deletions before insertions so the output is deterministic.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional

import numpy as np

from app.models.schema import PageAlignment

if TYPE_CHECKING:  # pragma: no cover
    from app.core.loader import LoadedDocument
    from app.core.render import PageRenderer

#: Pairs below this similarity are treated as delete + insert.
TAU = 0.15
#: Similarity at/above which a pair is a "match" (vs "modified").
MATCH_THRESHOLD = 0.999
#: Cap applied when anything differs, so changed pages are never "match".
_NOT_IDENTICAL_CAP = 0.998
#: Minimum number of tokens for a page to count as "has text".
_MIN_TOKENS = 3
#: Above this many cells, only a diagonal band of the matrix is evaluated.
_FULL_MATRIX_LIMIT = 400_000
_THUMB = 32
_RENDER_SIDE = 192

_TOKEN_RE = re.compile(r"\w+", re.UNICODE)


@dataclass
class PageFingerprint:
    tokens: int
    shingles: frozenset
    bag: Counter
    text_digest: str
    render_digest: str
    thumb: np.ndarray  # (1024,) float32, zero-mean, unit-norm (or zeros if flat)
    thumb_mean: float  # 0..255
    flat: bool  # thumbnail has (almost) no variance -> blank-ish page
    aspect: float  # width / height (display space)


# --------------------------------------------------------------- fingerprints
def _normalize_tokens(text: str) -> list[str]:
    text = unicodedata.normalize("NFKC", text).casefold()
    return _TOKEN_RE.findall(text)


def _shingles(tokens: list[str], k: int = 3) -> frozenset:
    if len(tokens) < k:
        return frozenset(hash(t) for t in tokens)
    return frozenset(hash(tuple(tokens[i : i + k])) for i in range(len(tokens) - k + 1))


def _resize_area(img: np.ndarray, size: int) -> np.ndarray:
    """Area-average resize of a 2-D uint8 image to size x size (no cv2/PIL dependency)."""
    from PIL import Image

    return np.asarray(Image.fromarray(img).resize((size, size), Image.BOX), dtype=np.float32)


def _thumbnail(doc: "LoadedDocument", index: int, renderer: "Optional[PageRenderer]") -> np.ndarray:
    if renderer is not None:
        return renderer.thumbnail(doc, index, _RENDER_SIDE)
    # Standalone path (no renderer): same rendering parameters as PageRenderer.thumbnail.
    from app.core.render import fitz, pixmap_to_array

    page = doc.fitz[index]
    zoom = _RENDER_SIDE / max(page.rect.width, page.rect.height, 1.0)
    pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), colorspace=fitz.csGRAY, alpha=False)
    return pixmap_to_array(pix)[:, :, 0]


def _fingerprint(doc: "LoadedDocument", index: int, renderer: "Optional[PageRenderer]") -> PageFingerprint:
    page = doc.fitz[index]
    try:
        text = page.get_text("text")
    except Exception:
        text = ""
    tokens = _normalize_tokens(text)
    gray = _thumbnail(doc, index, renderer)
    small = _resize_area(gray, _THUMB).reshape(-1)
    mean = float(small.mean())
    centered = small - mean
    norm = float(np.linalg.norm(centered))
    flat = norm < 1e-3 * small.size or float(small.std()) < 2.0
    thumb = (centered / norm).astype(np.float32) if not flat else np.zeros_like(centered, dtype=np.float32)
    rect = page.rect
    return PageFingerprint(
        tokens=len(tokens),
        shingles=_shingles(tokens),
        bag=Counter(tokens),
        text_digest=hashlib.sha1("\x1f".join(tokens).encode("utf-8")).hexdigest(),
        render_digest=hashlib.sha1(
            gray.tobytes() + f"{gray.shape}|{rect.width:.2f}x{rect.height:.2f}".encode()
        ).hexdigest(),
        thumb=thumb,
        thumb_mean=mean,
        flat=flat,
        aspect=float(rect.width / rect.height) if rect.height else 1.0,
    )


def page_fingerprints(doc: "LoadedDocument", renderer: "Optional[PageRenderer]" = None) -> list[PageFingerprint]:
    """Fingerprints of all pages of ``doc`` (cached on ``doc.cache``)."""
    cache = getattr(doc, "cache", None)
    if isinstance(cache, dict) and "align_fp" in cache:
        return cache["align_fp"]
    fps = [_fingerprint(doc, i, renderer) for i in range(doc.fitz.page_count)]
    if isinstance(cache, dict):
        cache["align_fp"] = fps
    return fps


# ----------------------------------------------------------------- similarity
def _jaccard_sets(a: frozenset, b: frozenset) -> float:
    if not a and not b:
        return 1.0
    inter = len(a & b)
    return inter / (len(a) + len(b) - inter) if inter else 0.0


def _jaccard_bags(a: Counter, b: Counter) -> float:
    if not a and not b:
        return 1.0
    inter = sum((a & b).values())
    union = sum((a | b).values())
    return inter / union if union else 0.0


def _thumb_similarity_matrix(fa: list[PageFingerprint], fb: list[PageFingerprint]) -> np.ndarray:
    """Vectorized thumbnail similarity for all pairs, in [0, 1]."""
    A = np.stack([f.thumb for f in fa]) if fa else np.zeros((0, _THUMB * _THUMB), np.float32)
    B = np.stack([f.thumb for f in fb]) if fb else np.zeros((0, _THUMB * _THUMB), np.float32)
    corr = np.clip(A @ B.T, 0.0, 1.0)  # Pearson correlation of zero-mean unit vectors
    flat_a = np.array([f.flat for f in fa], dtype=bool)[:, None]
    flat_b = np.array([f.flat for f in fb], dtype=bool)[None, :]
    # Two flat (blank / uniform) pages: correlation is undefined -> treat as same shape.
    corr = np.where(flat_a & flat_b, 1.0, corr)
    # One flat, one not: no structural agreement.
    corr = np.where(flat_a ^ flat_b, 0.0, corr)
    mean_a = np.array([f.thumb_mean for f in fa], dtype=np.float32)[:, None]
    mean_b = np.array([f.thumb_mean for f in fb], dtype=np.float32)[None, :]
    brightness = 1.0 - np.abs(mean_a - mean_b) / 255.0
    asp_a = np.array([f.aspect for f in fa], dtype=np.float32)[:, None]
    asp_b = np.array([f.aspect for f in fb], dtype=np.float32)[None, :]
    aspect = np.sqrt(np.minimum(asp_a, asp_b) / np.maximum(np.maximum(asp_a, asp_b), 1e-6))
    return (corr * brightness * aspect).astype(np.float64)


def _pair_similarity(a: PageFingerprint, b: PageFingerprint, thumb: float) -> float:
    if a.text_digest == b.text_digest and a.render_digest == b.render_digest:
        return 1.0
    a_text = a.tokens >= _MIN_TOKENS
    b_text = b.tokens >= _MIN_TOKENS
    if a_text and b_text:
        text = 0.5 * _jaccard_sets(a.shingles, b.shingles) + 0.5 * _jaccard_bags(a.bag, b.bag)
        sim = 0.8 * text + 0.2 * thumb
    elif not a_text and not b_text:
        sim = thumb
        if a.tokens or b.tokens:  # a couple of words (page numbers...) still count a little
            sim = 0.85 * thumb + 0.15 * _jaccard_bags(a.bag, b.bag)
    else:
        sim = 0.5 * thumb
    return float(min(max(sim, 0.0), _NOT_IDENTICAL_CAP))


def _jaccard_matrix(sa: list, sb: list) -> np.ndarray:
    """Exact set Jaccard for all pairs via a sparse binary product.

    Equivalent to :func:`_jaccard_sets` (both empty -> 1.0, disjoint -> 0.0).
    """
    from scipy import sparse  # scikit-image dependency

    vocab: dict = {}

    def build(sets: list) -> "sparse.csr_matrix":
        rows: list[int] = []
        cols: list[int] = []
        for r, s in enumerate(sets):
            for item in s:
                c = vocab.get(item)
                if c is None:
                    c = vocab[item] = len(vocab)
                rows.append(r)
                cols.append(c)
        data = np.ones(len(rows), dtype=np.float32)
        return sparse.csr_matrix((data, (rows, cols)), shape=(len(sets), max(1, len(vocab) + 1)))

    A = build(sa)
    B = build(sb)
    width = max(A.shape[1], B.shape[1])
    A.resize((A.shape[0], width))
    B.resize((B.shape[0], width))
    inter = (A @ B.T).toarray().astype(np.float64)
    la = np.array([len(s) for s in sa], dtype=np.float64)[:, None]
    lb = np.array([len(s) for s in sb], dtype=np.float64)[None, :]
    union = la + lb - inter
    with np.errstate(divide="ignore", invalid="ignore"):
        J = np.where(union > 0, inter / np.where(union > 0, union, 1.0), 1.0)
    return J


def _bag_items(bag: Counter) -> list[tuple[str, int]]:
    """Multiset -> set of (token, k-th occurrence); set Jaccard of these equals bag Jaccard."""
    return [(t, k) for t, c in bag.items() for k in range(c)]


def _vectorized_similarity(fa: list[PageFingerprint], fb: list[PageFingerprint], thumbs: np.ndarray) -> np.ndarray:
    """Vectorized :func:`_pair_similarity` over the full matrix (exact, not approximate)."""
    js = _jaccard_matrix([f.shingles for f in fa], [f.shingles for f in fb])
    jb = _jaccard_matrix([_bag_items(f.bag) for f in fa], [_bag_items(f.bag) for f in fb])
    ta = np.array([f.tokens for f in fa])[:, None]
    tb = np.array([f.tokens for f in fb])[None, :]
    a_text = ta >= _MIN_TOKENS
    b_text = tb >= _MIN_TOKENS
    text = 0.5 * js + 0.5 * jb
    both = 0.8 * text + 0.2 * thumbs
    neither = np.where((ta > 0) | (tb > 0), 0.85 * thumbs + 0.15 * jb, thumbs)
    sim = np.where(a_text & b_text, both, np.where(~a_text & ~b_text, neither, 0.5 * thumbs))
    sim = np.clip(sim, 0.0, _NOT_IDENTICAL_CAP)
    td_a = np.array([f.text_digest for f in fa], dtype=object)[:, None]
    td_b = np.array([f.text_digest for f in fb], dtype=object)[None, :]
    rd_a = np.array([f.render_digest for f in fa], dtype=object)[:, None]
    rd_b = np.array([f.render_digest for f in fb], dtype=object)[None, :]
    same = (td_a == td_b) & (rd_a == rd_b)
    return np.where(same, 1.0, sim).astype(np.float64)


def similarity_matrix(
    fa: list[PageFingerprint], fb: list[PageFingerprint]
) -> np.ndarray:
    """Similarity of every page pair; cells outside the evaluation band are NaN."""
    n, m = len(fa), len(fb)
    S = np.full((n, m), np.nan, dtype=np.float64)
    if n == 0 or m == 0:
        return S
    thumbs = _thumb_similarity_matrix(fa, fb)
    if n * m <= _FULL_MATRIX_LIMIT:
        band = None
        try:
            return _vectorized_similarity(fa, fb, thumbs)
        except Exception:  # pragma: no cover - scipy missing: exact per-pair loop below
            pass
    else:
        band = max(64, abs(n - m) + 32)
    for i in range(n):
        if band is None:
            js = range(m)
        else:
            center = int(round(i * (m - 1) / max(n - 1, 1)))
            js = range(max(0, center - band), min(m, center + band + 1))
        fi = fa[i]
        for j in js:
            S[i, j] = _pair_similarity(fi, fb[j], float(thumbs[i, j]))
    return S


# ------------------------------------------------------------------ alignment
def _needleman_wunsch(S: np.ndarray) -> list[tuple[Optional[int], Optional[int]]]:
    """Global alignment maximizing sum(S - TAU) over chosen pairs; gaps cost 0.

    Returns a list of (i, j) with None on the gap side, in document order.
    """
    n, m = S.shape
    pair = np.where(np.isnan(S), -np.inf, S - TAU)
    H = np.zeros((n + 1, m + 1), dtype=np.float64)
    # Row 0 / column 0 are all-gap prefixes: score 0.
    for i in range(1, n + 1):
        diag = H[i - 1, :-1] + pair[i - 1]  # candidates for H[i, 1:]
        up = H[i - 1, 1:]
        best = np.maximum(diag, up)
        row = np.empty(m + 1, dtype=np.float64)
        row[0] = 0.0
        row[1:] = best
        # Horizontal gap (insert) with zero cost == running maximum along the row.
        H[i] = np.maximum.accumulate(row)

    # Traceback, preferring diagonal > up (delete) > left (insert) on ties.
    eps = 1e-9
    i, j = n, m
    path: list[tuple[Optional[int], Optional[int]]] = []
    while i > 0 or j > 0:
        if i > 0 and j > 0 and np.isfinite(pair[i - 1, j - 1]) and abs(H[i, j] - (H[i - 1, j - 1] + pair[i - 1, j - 1])) <= eps:
            path.append((i - 1, j - 1))
            i, j = i - 1, j - 1
        elif i > 0 and abs(H[i, j] - H[i - 1, j]) <= eps:
            path.append((i - 1, None))
            i -= 1
        else:
            path.append((None, j - 1))
            j -= 1
    path.reverse()
    return path


def _normalize_gap_runs(path: list[tuple[Optional[int], Optional[int]]]) -> list[tuple[Optional[int], Optional[int]]]:
    """Within each run of consecutive gaps emit deletions (baseline-only) before insertions."""
    out: list[tuple[Optional[int], Optional[int]]] = []
    run_del: list[tuple[Optional[int], Optional[int]]] = []
    run_ins: list[tuple[Optional[int], Optional[int]]] = []

    def flush() -> None:
        out.extend(sorted(run_del, key=lambda t: t[0]))
        out.extend(sorted(run_ins, key=lambda t: t[1]))
        run_del.clear()
        run_ins.clear()

    for i, j in path:
        if i is not None and j is not None:
            flush()
            out.append((i, j))
        elif j is None:
            run_del.append((i, j))
        else:
            run_ins.append((i, j))
    flush()
    return out


def align_pages(
    baseline: "LoadedDocument",
    candidate: "LoadedDocument",
    renderer: "Optional[PageRenderer]" = None,
) -> list[PageAlignment]:
    """Align pages of ``baseline`` and ``candidate``; see the module docstring."""
    fa = page_fingerprints(baseline, renderer)
    fb = page_fingerprints(candidate, renderer)
    n, m = len(fa), len(fb)

    # Fast path: same page count and every page pair identical.
    if n == m and all(
        a.text_digest == b.text_digest and a.render_digest == b.render_digest for a, b in zip(fa, fb)
    ):
        return [PageAlignment(baseline_page=i, candidate_page=i, kind="match", similarity=1.0) for i in range(n)]

    S = similarity_matrix(fa, fb)
    path = _normalize_gap_runs(_needleman_wunsch(S)) if n and m else (
        [(i, None) for i in range(n)] + [(None, j) for j in range(m)]
    )

    rows: list[PageAlignment] = []
    for i, j in path:
        if i is not None and j is not None:
            sim = float(S[i, j]) if not np.isnan(S[i, j]) else 0.0
            if sim < TAU:  # safety net: never force-match dissimilar pages
                rows.append(PageAlignment(baseline_page=i, candidate_page=None, kind="deleted", similarity=0.0))
                rows.append(PageAlignment(baseline_page=None, candidate_page=j, kind="inserted", similarity=0.0))
                continue
            kind = "match" if sim >= MATCH_THRESHOLD else "modified"
            rows.append(PageAlignment(baseline_page=i, candidate_page=j, kind=kind, similarity=round(sim, 4)))
        elif j is None:
            rows.append(PageAlignment(baseline_page=i, candidate_page=None, kind="deleted", similarity=0.0))
        else:
            rows.append(PageAlignment(baseline_page=None, candidate_page=j, kind="inserted", similarity=0.0))
    return rows


def identity_alignment(page_count: int) -> list[PageAlignment]:
    """Alignment of a document with a byte-identical copy of itself."""
    return [PageAlignment(baseline_page=i, candidate_page=i, kind="match", similarity=1.0) for i in range(page_count)]
