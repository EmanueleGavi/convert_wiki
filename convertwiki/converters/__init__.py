"""Universal file -> Markdown conversion."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .base import (ConversionError, ConversionResult, Source, convert, convert_bytes, convert_file,
                   find_converter, supported_formats)


def import_into_vault(vault, data: bytes, name: str, *, folder: str = "imported", attachments_folder: str = "attachments",
                      extra_meta: dict[str, Any] | None = None, note_id: str | None = None):
    """Convert ``data`` and store it as a note (plus extracted attachments) in ``vault``.

    Returns ``(note, result)``.
    """
    from ..vault.parser import safe_filename

    result = convert(Source(data, name))
    for att_name, blob in result.attachments.items():
        saved = vault.save_attachment(att_name, blob, attachments_folder)
        if saved.name != att_name:
            result.markdown = result.markdown.replace(f"[[{att_name}", f"[[{saved.name}")
    content = result.with_frontmatter(extra_meta)
    if note_id is None:
        base = safe_filename(Path(name).stem)
        note_id = f"{folder.strip('/')}/{base}" if folder.strip("/") else base
        existing = vault._notes.get(note_id)
        if existing is not None and existing.frontmatter.get("source") != name:
            # a different file with the same stem (e.g. report.docx vs report.pdf) -> keep both
            ext = Path(name).suffix.lstrip(".").lower()
            note_id = f"{note_id} ({ext})" if ext else f"{note_id} 2"
    note = vault.write(note_id, content)
    vault.events.emit("file.converted", {"id": note.id, "source": name, "converter": result.converter,
                                         "warnings": result.warnings})
    return note, result


__all__ = ["ConversionError", "ConversionResult", "Source", "convert", "convert_bytes", "convert_file",
           "find_converter", "supported_formats", "import_into_vault"]
