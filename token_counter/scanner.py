"""Dispatch a file to its handler; anything that cannot be parsed stays in the report with zero tokens."""

from __future__ import annotations

import hashlib
import re

from . import containers as c
from .core import Options, Row, Source
from .detect import category, detect
from .duration import media_duration
from .docs import count_ole_strings, count_pdf, count_xls, count_xlsx, count_zip_document
from .media import count_binary, count_image, count_text_file
from .tokens import count_base64

_PIP_NAMES = {"PIL": "Pillow", "pypdf": "pypdf", "openpyxl": "openpyxl", "xlrd": "xlrd",
              "olefile": "olefile", "extract_msg": "extract-msg", "py7zr": "py7zr", "rarfile": "rarfile"}


def _empty(src: Source, row: Row, opts: Options) -> None:
    row.method = "empty file"


# Median bitrates of files with a readable duration in a Seva mail export (Gmail Vault object 020)
_VIDEO_BYTES_PER_SEC = 650_000
_AUDIO_BYTES_PER_SEC = 16_000
_AUDIO_FORMATS = {"mp3", "m4a", "wav", "ogg", "opus", "oga", "flac", "aac", "wma", "amr", "aiff", "aif"}


def _media(src: Source, row: Row, opts: Options) -> None:
    count_binary(src, row, opts)
    if not opts.speech or opts.languages_only:
        row.notes.append("audio/video: no text, needs transcription")
        return
    seconds, how = media_duration(src)
    if seconds is None:
        # No duration in the header: estimate it from the size at a typical bitrate
        row.media_no_duration = True
        audio = row.fmt in _AUDIO_FORMATS
        seconds = row.size / (_AUDIO_BYTES_PER_SEC if audio else _VIDEO_BYTES_PER_SEC)
        how = "estimated from size"
    row.media_seconds = round(seconds, 1)
    row.media_speech_tokens = round(seconds / 60 * opts.speech_tokens_per_minute)
    row.method = f"speech tokens from duration ({how})"


HANDLERS = {
    "empty": _empty,
    "text": count_text_file,
    "image": count_image,
    "media": _media,
    "binary": count_binary,
    "pdf": count_pdf,
    "xlsx": count_xlsx,
    "xls": count_xls,
    "docx": lambda s, r, o: count_zip_document(s, r, o, "docx"),
    "pptx": lambda s, r, o: count_zip_document(s, r, o, "pptx"),
    "odf": lambda s, r, o: count_zip_document(s, r, o, "odf"),
    "epub": lambda s, r, o: count_zip_document(s, r, o, "epub"),
    "doc": lambda s, r, o: count_ole_strings(s, r, o, "doc"),
    "ppt": lambda s, r, o: count_ole_strings(s, r, o, "ppt"),
}

# Containers yield one row per member; e-mail also keeps a row for its own headers and text.
CONTAINERS = {
    "zip": lambda s, o, r: c.scan_zip(s, o, scan),
    "tar": lambda s, o, r: c.scan_tar(s, o, scan),
    "gzip": lambda s, o, r: c.scan_compressed(s, o, scan, "gzip"),
    "bzip2": lambda s, o, r: c.scan_compressed(s, o, scan, "bzip2"),
    "xz": lambda s, o, r: c.scan_compressed(s, o, scan, "xz"),
    "7z": lambda s, o, r: c.scan_7z(s, o, scan),
    "rar": lambda s, o, r: c.scan_rar(s, o, scan),
    "mbox": lambda s, o, r: c.scan_mbox(s, o, scan),
    "eml": lambda s, o, r: c.scan_eml(s, o, scan, r),
    "msg": lambda s, o, r: c.scan_msg(s, o, scan, r),
}


def _describe(error: Exception) -> str:
    if isinstance(error, ImportError) and error.name:
        pkg = _PIP_NAMES.get(error.name.split(".")[0], error.name)
        return f"missing package {pkg} (pip install {pkg})"
    text = str(error).strip() or type(error).__name__
    return text[:200]


def _fallback(src: Source, row: Row, opts: Options, error: Exception) -> Row:
    row.chars, row.text_tokens, row.images, row.image_tokens = 0, 0, 0, 0
    row.notes.append(f"not parsed: {_describe(error)}")
    row.clean_text_tokens = row.clean_chars = 0
    row.media_seconds, row.media_speech_tokens = 0.0, 0
    row.language_counts = {} if opts.languages else None
    row.language_excluded_letters = 0
    row.clean_counted = False
    row.error = True
    count_binary(src, row, opts)
    return row


def _attachment(src: Source) -> bool:
    return src.attachment or any(
        re.match(r"^(?:attachments?|вложения)(?:$|[-_ .])", part, re.I)
        for part in src.path.replace("\\", "/").replace("!/", "/").split("/")
    )


def _metadata(src: Source, kind: str, row: Row) -> None:
    from .metadata.extract import extract

    try:
        row.meta, row.meta_error = extract(src, kind)
    except OSError:
        row.meta = None  # an unreadable file is already a read error of the token count


def scan(src: Source, opts: Options) -> list[Row]:
    if not getattr(opts, "languages", False):
        return _scan(src, opts)
    from .languages import batched

    # One language batch spans all rows of a file, archive or mailbox: short e-mails and
    # messages are detected together on all cores instead of one tiny batch per row.
    with batched():
        return _scan(src, opts)


def _scan(src: Source, opts: Options) -> list[Row]:
    capture_note = ""
    signature = b""
    try:
        if getattr(opts, "figma", False):
            try:
                from .figma import capture

                capture(src, opts)
            except Exception as error:
                capture_note = f"Figma input not captured ({src.path}): {_describe(error)}"
        signature = src.head(4) if src.size else b""
        kind = detect(src)
    except OSError as e:  # unreadable file: report it, don't stop the scan
        return [Row(src.path, "error", src.ext.lstrip(".") or "?", "error", src.size, counted=False, error=True,
                    clean_counted=False, is_attachment=_attachment(src),
                    notes=[f"unreadable: {_describe(e)}"] + ([capture_note] if capture_note else []))]
    except Exception:
        kind = "binary"
    # A bad/encrypted ZIP mimetype entry must not hide every other member during format detection.
    if kind == "binary" and signature in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
        kind = "zip"
    row = Row(src.path, category(kind, src), src.ext.lstrip(".") or kind, "", src.size)
    if kind in {"zip", "tar", "gzip", "bzip2", "xz", "7z", "rar"}:
        row.category = "archive"
    src.attachment = _attachment(src)
    row.is_attachment = src.attachment or kind in {"image", "media", "binary"}
    try:
        if kind in CONTAINERS:
            if src.depth >= opts.max_depth:
                row.category, row.method = "skipped", "skipped"
                row.counted = row.clean_counted = False
                row.notes.append("containers nested too deep (--max-depth)")
                rows = [row]
            else:
                rows = CONTAINERS[kind](src, opts, row)
            if not rows:
                row.category, row.method = "archive", "empty archive"
                rows = [row]
        else:
            HANDLERS[kind](src, row, opts)
            rows = [row]
    except Exception as e:
        rows = [_fallback(src, row, opts, e)]
    if capture_note:
        rows[0].notes.append(capture_note)
    # Archives are not records themselves; their members are scanned individually.
    # An e-mail message is a record: its own row carries the message metadata.
    if getattr(opts, "metadata", False) and rows[0] is row and (kind not in CONTAINERS or kind in ("eml", "msg")):
        _metadata(src, kind, row)
    if rows[0] is row and not row.checksum:
        try:
            checksum = hashlib.sha256()
            with src.open() as stream:
                while chunk := stream.read(1 << 20):
                    checksum.update(chunk)
            row.checksum = checksum.hexdigest()
        except OSError:
            pass
    if opts.base64 and not opts.languages_only and rows[0] is row:
        try:
            with src.open() as f:
                row.base64_tokens = count_base64(f)[0]
        except OSError as e:
            row.notes.append(f"base64 not counted: {_describe(e)}")
    return rows
