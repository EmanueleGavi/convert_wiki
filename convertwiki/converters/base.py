"""Converter framework: result type, registry and dispatch by extension / MIME type."""

from __future__ import annotations

import mimetypes
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import mdutils


class ConversionError(Exception):
    pass


@dataclass
class ConversionResult:
    markdown: str
    title: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    attachments: dict[str, bytes] = field(default_factory=dict)   # file name -> bytes (images, ...)
    warnings: list[str] = field(default_factory=list)
    converter: str = ""

    def with_frontmatter(self, extra: dict[str, Any] | None = None) -> str:
        from ..vault.parser import render_frontmatter

        meta = {k: v for k, v in {**self.metadata, **(extra or {})}.items() if v not in (None, "", [], {})}
        if self.title and "title" not in meta:
            meta = {"title": self.title, **meta}
        return render_frontmatter(_jsonable(meta), self.markdown)


def _jsonable(v: Any) -> Any:
    if isinstance(v, dict):
        return {str(k): _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple, set)):
        return [_jsonable(x) for x in v]
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, (str, int, float, bool)) or v is None:
        return v
    return str(v)


@dataclass
class Source:
    """Input handed to converters: always has bytes, a name and (optionally) a real path."""

    data: bytes
    name: str
    path: Path | None = None
    mime: str | None = None
    attachment_prefix: str = ""  # used to namespace extracted images

    @property
    def ext(self) -> str:
        return Path(self.name).suffix.lower().lstrip(".")

    @property
    def stem(self) -> str:
        return Path(self.name).stem

    def text(self) -> str:
        return decode_text(self.data)

    def attachment_name(self, name: str) -> str:
        prefix = self.attachment_prefix or mdutils_safe(self.stem)
        return f"{prefix}-{Path(name).name}"


def mdutils_safe(s: str) -> str:
    import re

    return re.sub(r"[^\w\-.]+", "_", s).strip("_")[:60] or "file"


def decode_text(data: bytes) -> str:
    for bom, enc in ((b"\xef\xbb\xbf", "utf-8-sig"), (b"\xff\xfe", "utf-16"), (b"\xfe\xff", "utf-16")):
        if data.startswith(bom):
            return data.decode(enc, errors="replace")
    for enc in ("utf-8", "cp1252", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


ConverterFn = Callable[[Source], ConversionResult]


@dataclass
class ConverterSpec:
    name: str
    fn: ConverterFn
    extensions: tuple[str, ...]
    mimes: tuple[str, ...] = ()
    requires: tuple[str, ...] = ()   # optional python modules

    def available(self) -> bool:
        import importlib.util

        return all(importlib.util.find_spec(m) is not None for m in self.requires)


_REGISTRY: list[ConverterSpec] = []


def register(name: str, extensions: tuple[str, ...], mimes: tuple[str, ...] = (), requires: tuple[str, ...] = ()):
    def deco(fn: ConverterFn) -> ConverterFn:
        _REGISTRY.append(ConverterSpec(name, fn, tuple(e.lower() for e in extensions), mimes, requires))
        return fn

    return deco


def registry() -> list[ConverterSpec]:
    from . import formats  # noqa: F401  (ensures registration)

    return _REGISTRY


def supported_formats() -> list[dict[str, Any]]:
    return [{"name": s.name, "extensions": list(s.extensions), "available": s.available(),
             "requires": list(s.requires)} for s in registry()]


def find_converter(name: str, mime: str | None = None, data: bytes | None = None) -> ConverterSpec | None:
    ext = Path(name).suffix.lower().lstrip(".")
    specs = registry()
    matches = [s for s in specs if ext in s.extensions]
    if matches:
        return next((s for s in matches if s.available()), matches[0])
    mime = mime or mimetypes.guess_type(name)[0]
    if mime:
        for s in specs:
            if mime in s.mimes or any(mime.startswith(m.rstrip("*")) for m in s.mimes if m.endswith("*")):
                return s
    if data is not None:
        sniffed = sniff(data)
        if sniffed:
            return find_converter(f"x.{sniffed}")
    return None


def sniff(data: bytes) -> str | None:
    head = data[:8]
    if head.startswith(b"%PDF"):
        return "pdf"
    if head.startswith(b"PK\x03\x04"):
        import io
        import zipfile

        try:
            names = zipfile.ZipFile(io.BytesIO(data)).namelist()
        except zipfile.BadZipFile:
            return None
        if "word/document.xml" in names:
            return "docx"
        if "ppt/presentation.xml" in names:
            return "pptx"
        if "xl/workbook.xml" in names:
            return "xlsx"
        if "content.xml" in names:
            return "odt"
        if "META-INF/container.xml" in names:
            return "epub"
        return "zip"
    if head.startswith(b"{\\rtf"):
        return "rtf"
    if head[:4] in (b"\x89PNG", b"GIF8") or head[:3] == b"\xff\xd8\xff":
        return "png"
    stripped = data[:200].lstrip().lower()
    if stripped.startswith((b"<!doctype html", b"<html")):
        return "html"
    if stripped.startswith(b"<?xml"):
        return "xml"
    if stripped.startswith((b"{", b"[")):
        return "json"
    try:
        data[:4096].decode("utf-8")
        return "txt"
    except UnicodeDecodeError:
        return None


# Legacy binary office formats are converted through LibreOffice if available.
LEGACY_OFFICE = {"doc": "docx", "dot": "docx", "xls": "xlsx", "ppt": "pptx", "pps": "pptx", "wpd": "docx",
                 "pages": "docx", "numbers": "xlsx", "key": "pptx", "vsd": "pdf", "vsdx": "pdf", "pub": "pdf"}


def libreoffice_convert(src: Source, target_ext: str) -> Source:
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        raise ConversionError(
            f".{src.ext} requires LibreOffice (soffice) to be installed for conversion to .{target_ext}")
    with tempfile.TemporaryDirectory() as tmp:
        inp = Path(tmp) / f"input.{src.ext}"
        inp.write_bytes(src.data)
        subprocess.run([soffice, "--headless", "--convert-to", target_ext, "--outdir", tmp, str(inp)],
                       check=True, capture_output=True, timeout=180)
        out = Path(tmp) / f"input.{target_ext}"
        if not out.exists():
            raise ConversionError("LibreOffice conversion failed")
        return Source(out.read_bytes(), f"{src.stem}.{target_ext}", attachment_prefix=src.attachment_prefix)


def convert(source: Source, *, add_frontmatter: bool = False) -> ConversionResult:
    if source.ext in LEGACY_OFFICE:
        source = libreoffice_convert(source, LEGACY_OFFICE[source.ext])
    spec = find_converter(source.name, source.mime, source.data)
    if spec is None:
        raise ConversionError(f"unsupported format: {source.name}")
    if not spec.available():
        raise ConversionError(f"converter '{spec.name}' needs: pip install {' '.join(spec.requires)}")
    result = spec.fn(source)
    result.converter = spec.name
    result.markdown = mdutils.normalize(result.markdown)
    result.metadata.setdefault("source", source.name)
    result.metadata.setdefault("converted", datetime.now(timezone.utc).isoformat(timespec="seconds"))
    result.metadata.setdefault("converter", spec.name)
    if not result.title:
        result.title = source.stem
    if add_frontmatter:
        result.markdown = result.with_frontmatter()
    return result


def convert_bytes(data: bytes, name: str, *, mime: str | None = None, **kw: Any) -> ConversionResult:
    return convert(Source(data, name, mime=mime), **kw)


def convert_file(path: str | Path, **kw: Any) -> ConversionResult:
    p = Path(path)
    if not p.is_file():
        raise ConversionError(f"not a file: {p}")
    return convert(Source(p.read_bytes(), p.name, path=p), **kw)


def env_flag(name: str) -> bool:
    return os.environ.get(name, "").lower() in {"1", "true", "yes"}
