"""Artifact storage (PNG snapshots, heatmaps) inside a job's artifacts dir."""

from __future__ import annotations

import os
import re
import threading
import uuid
from pathlib import Path
from typing import Union

import numpy as np
from PIL import Image

_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


def sanitize_name(name: str, default_suffix: str = ".png") -> str:
    """Make an artifact name safe: flat file name of [A-Za-z0-9._-] only."""
    base = os.path.basename(str(name).replace("\\", "/"))
    base = _SAFE_RE.sub("_", base).strip("._") or "artifact"
    if default_suffix and not os.path.splitext(base)[1]:
        base += default_suffix
    return base[:200]


class ArtifactStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._root_resolved = self.root.resolve()
        self._lock = threading.Lock()

    def path(self, name: str) -> Path:
        """Absolute path of an artifact; raises ValueError on traversal attempts."""
        safe = sanitize_name(name, default_suffix="")
        p = (self._root_resolved / safe).resolve()
        if p.parent != self._root_resolved:
            raise ValueError(f"Invalid artifact name: {name!r}")
        return p

    def exists(self, name: str) -> bool:
        try:
            return self.path(name).is_file()
        except ValueError:
            return False

    def save_png(self, name: str, image: Union[np.ndarray, Image.Image]) -> str:
        """Save ``image`` (ndarray gray/RGB/RGBA uint8, or PIL image) as PNG; returns the sanitized name."""
        safe = sanitize_name(name, ".png")
        if not safe.lower().endswith(".png"):
            safe = os.path.splitext(safe)[0] + ".png"
        img = self._to_pil(image)
        target = self.path(safe)
        tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
        img.save(tmp, format="PNG", compress_level=6)
        with self._lock:
            os.replace(tmp, target)
        return safe

    @staticmethod
    def _to_pil(image: Union[np.ndarray, Image.Image]) -> Image.Image:
        if isinstance(image, Image.Image):
            if image.mode not in ("RGB", "RGBA", "L", "LA", "P"):
                image = image.convert("RGBA" if "A" in image.mode else "RGB")
            return image
        arr = np.asarray(image)
        if arr.dtype != np.uint8:
            if np.issubdtype(arr.dtype, np.floating):
                mx = float(np.nanmax(arr)) if arr.size else 0.0
                arr = arr * 255.0 if mx <= 1.0 else arr
            arr = np.clip(np.nan_to_num(arr), 0, 255).astype(np.uint8)
        if arr.ndim == 2:
            return Image.fromarray(arr, "L")
        if arr.ndim == 3 and arr.shape[2] == 1:
            return Image.fromarray(arr[:, :, 0], "L")
        if arr.ndim == 3 and arr.shape[2] == 3:
            return Image.fromarray(np.ascontiguousarray(arr), "RGB")
        if arr.ndim == 3 and arr.shape[2] == 4:
            return Image.fromarray(np.ascontiguousarray(arr), "RGBA")
        raise ValueError(f"Unsupported image array shape {arr.shape}")
