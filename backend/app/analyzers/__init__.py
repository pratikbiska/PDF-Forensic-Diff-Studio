"""Analyzer registry.

Modules are imported defensively: a broken or missing analyzer module must not
take the whole application down.  Import failures are recorded in
``ANALYZER_IMPORT_ERRORS`` and surfaced by the engine as ``AnalyzerError``.
"""

from __future__ import annotations

import importlib
import logging
from typing import TYPE_CHECKING

from app.analyzers.base import BaseAnalyzer

log = logging.getLogger(__name__)

#: registry key -> (module, class name).  Order = execution order.
_SPECS: dict[str, tuple[str, str]] = {
    "container": ("app.analyzers.container", "ContainerAnalyzer"),
    "metadata": ("app.analyzers.metadata", "MetadataAnalyzer"),
    "text": ("app.analyzers.text", "TextAnalyzer"),
    "typography": ("app.analyzers.typography", "TypographyAnalyzer"),
    "visual": ("app.analyzers.visual", "VisualAnalyzer"),
    "assets": ("app.analyzers.assets", "AssetsAnalyzer"),
    "interactive": ("app.analyzers.interactive", "InteractiveAnalyzer"),
}

#: All analyzer names in canonical order (including ones that failed to import).
ANALYZER_NAMES: list[str] = list(_SPECS)

ANALYZERS: dict[str, type[BaseAnalyzer]] = {}
ANALYZER_IMPORT_ERRORS: dict[str, str] = {}

for _name, (_module, _cls) in _SPECS.items():
    try:
        ANALYZERS[_name] = getattr(importlib.import_module(_module), _cls)
    except Exception as _exc:  # pragma: no cover - only when a module is broken
        ANALYZER_IMPORT_ERRORS[_name] = f"{type(_exc).__name__}: {_exc}"
        log.error("Analyzer %r could not be imported: %s", _name, _exc)

LITE_ANALYZERS: list[str] = ["container", "metadata", "text", "visual"]

if TYPE_CHECKING:  # pragma: no cover
    from app.analyzers.assets import AssetsAnalyzer  # noqa: F401
    from app.analyzers.container import ContainerAnalyzer  # noqa: F401
    from app.analyzers.interactive import InteractiveAnalyzer  # noqa: F401
    from app.analyzers.metadata import MetadataAnalyzer  # noqa: F401
    from app.analyzers.text import TextAnalyzer  # noqa: F401
    from app.analyzers.typography import TypographyAnalyzer  # noqa: F401
    from app.analyzers.visual import VisualAnalyzer  # noqa: F401

__all__ = ["ANALYZERS", "ANALYZER_NAMES", "ANALYZER_IMPORT_ERRORS", "LITE_ANALYZERS", "BaseAnalyzer"]
