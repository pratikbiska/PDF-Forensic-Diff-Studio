"""JSON exporter: the canonical machine-readable report."""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from app.models.schema import JobReport

log = logging.getLogger(__name__)

_SURROGATES_RE = re.compile(r"[\ud800-\udfff]")


def _clean(value: Any) -> Any:
    """Replace lone surrogates (not encodable as UTF-8) with U+FFFD, recursively."""
    if isinstance(value, str):
        return _SURROGATES_RE.sub("\ufffd", value)
    if isinstance(value, dict):
        return {_clean(k) if isinstance(k, str) else k: _clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    return value


def _serialize(report: JobReport) -> str:
    try:
        return report.model_dump_json(indent=2)
    except Exception as exc:  # e.g. lone surrogates extracted from a hostile PDF
        log.warning("model_dump_json failed (%s); falling back to sanitized serialization", exc)
        data = _clean(report.model_dump(mode="python"))
        return json.dumps(data, indent=2, ensure_ascii=False, default=str)


def export_json(report: JobReport, out_path: Path) -> Path:
    """Write ``report`` as pretty-printed UTF-8 JSON (atomic replace) and return the path."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = _serialize(report)
    fd, tmp = tempfile.mkstemp(prefix=".report_", suffix=".json.tmp", dir=str(out_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
        os.replace(tmp, out_path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return out_path
