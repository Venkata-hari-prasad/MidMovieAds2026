"""Read the verified repair manifest during filesystem media discovery."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[2]
SUPPORTED_EXTENSIONS = {".mp4", ".mkv"}


def requires_preflight(media_root: str | Path) -> bool:
    return Path(media_root).expanduser().resolve() == (PROJECT_ROOT / "videos").resolve()


def load_repair_manifest(media_root: str | Path) -> dict[str, dict[str, Any]]:
    """Load validated source records; production discovery requires Step 1."""
    root = Path(media_root).expanduser().resolve()
    manifest_path = root / "output" / "repair_manifest.json"
    if not manifest_path.is_file():
        if requires_preflight(root):
            raise ValueError("Media preflight has not run. Start with 11_REPAIR.bat before scheduling.")
        return {}
    try:
        document = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Could not read the media repair manifest: {exc}") from exc
    if not isinstance(document, dict) or document.get("final_status") not in {"PASS", "WARNING"}:
        raise ValueError(
            "The last media preflight did not finish with usable media "
            f"(status: {document.get('final_status') if isinstance(document, dict) else 'invalid manifest'}). "
            "Resolve or repair the flagged files, then rerun 11_REPAIR.bat."
        )
    records = document.get("files")
    if not isinstance(records, list):
        raise ValueError("The media repair manifest has no valid file inventory. Rerun 11_REPAIR.bat.")
    return {
        os.path.normcase(str(Path(record["path"]).resolve())): record
        for record in records
        if isinstance(record, dict) and isinstance(record.get("path"), str)
    }


def media_record_for(source_path: str | Path, records: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    """Return the preflight record for a source path using the manifest key format."""
    source = Path(source_path).expanduser().resolve()
    return records.get(os.path.normcase(str(source)))


def resolve_media_path(
    source_path: str | Path,
    records: dict[str, dict[str, Any]],
    *,
    require_record: bool = False,
) -> Path:
    """Return a current verified repair copy, or the unchanged source path."""
    source = Path(source_path).resolve()
    if source.suffix.lower() not in SUPPORTED_EXTENSIONS:
        return source
    key = os.path.normcase(str(source))
    record = records.get(key)
    if record is None:
        if require_record:
            raise ValueError(f"Media changed or was added after preflight. Run 11_REPAIR.bat again: {source}")
        return source
    try:
        stat = source.stat()
    except OSError as exc:
        raise ValueError(f"Could not verify preflight identity for {source}: {exc}") from exc
    if (record.get("source_size_bytes") != stat.st_size
            or record.get("source_mtime_ns") != stat.st_mtime_ns):
        raise ValueError(f"Media changed after preflight. Run 11_REPAIR.bat again: {source}")
    repaired_path = record.get("repaired_path")
    if repaired_path:
        resolved = Path(repaired_path).resolve()
        if not resolved.is_file():
            raise ValueError(f"Verified repaired copy is missing. Run 11_REPAIR.bat again: {resolved}")
        return resolved
    return source
