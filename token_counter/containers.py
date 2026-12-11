"""Containers scanned recursively: archives and e-mail. Every member becomes its own report row."""

from __future__ import annotations

import bz2
import email
import email.policy
import gzip
import lzma
import mmap
import mimetypes
import os
import re
import stat
import tarfile
import tempfile
import unicodedata
import zipfile
from collections import Counter
from pathlib import Path, PureWindowsPath
from typing import BinaryIO, Callable

from .core import Options, Row, Source
from .tokens import TextCounter
from .clean import feed_content

ScanFn = Callable[[Source, Options], list[Row]]

JUNK_NAMES = {".DS_Store", "Thumbs.db", "desktop.ini"}


def is_junk(name: str) -> bool:
    name = name.replace("\\", "/")
    base = os.path.basename(name.rstrip("/"))
    return base in JUNK_NAMES or base.startswith("._") or "__MACOSX/" in name


def _skipped(parent: Source, name: str, size: int, reason: str) -> Row:
    name = _member_name(name)
    fmt = os.path.splitext(name)[1].lstrip(".").lower() or "?"
    return Row(f"{parent.path}!/{name}", "skipped", fmt, "skipped", size, counted=False,
               clean_counted=False, is_attachment=parent.attachment, notes=[reason])


def _member_name(name: str) -> str:
    return name.replace("\\", "/").strip("/") or "unnamed"


def _error_text(error: Exception) -> str:
    return f"{type(error).__name__}: {str(error).strip()}"[:240]


def _member_error(parent: Source, name: str, size: int, error: Exception) -> Row:
    row = _skipped(parent, name, size, f"archive member not parsed: {_error_text(error)}")
    row.category, row.method, row.error = "error", "archive member not parsed", True
    return row


def _archive_error(src: Source, error: Exception) -> Row:
    # A damaged directory/tail must not replace rows already produced for its members.
    return Row(src.path, "archive", src.ext.lstrip(".") or "?", "archive not fully read", src.size,
               counted=False, clean_counted=False, error=True, is_attachment=src.attachment,
               notes=[f"archive not fully read: {_error_text(error)}"])


class _MemberTooLarge(Exception):
    def __init__(self, size: int):
        self.size = size


def _check_size(actual: int, expected: int | None, opts: Options) -> None:
    if actual > opts.max_member_bytes:
        raise _MemberTooLarge(actual)
    if expected is not None and actual != expected:
        raise EOFError(f"archive member size mismatch: expected {expected} bytes, got {actual}")


def _scan_member(parent: Source, name: str, size: int | None, opener: Callable[[], BinaryIO],
                 opts: Options, scan: ScanFn) -> list[Row]:
    """Isolate both extraction and handler errors to the member that caused them."""
    if size is not None and size > opts.max_member_bytes:
        return [_skipped(parent, name, size, "larger than --max-member-mb")]
    try:
        with opener() as stream:
            if size is not None and size > SPILL_BYTES:
                return _scan_spilled(parent, name, stream, opts, scan, expected=size)
            data = bytearray()
            while chunk := stream.read(min(1 << 20, opts.max_member_bytes - len(data) + 1)):
                data.extend(chunk)
                if len(data) > opts.max_member_bytes:
                    raise _MemberTooLarge(len(data))
                if len(data) > SPILL_BYTES:
                    return _scan_spilled(parent, name, stream, opts, scan, expected=size, initial=data)
            _check_size(len(data), size, opts)
            return scan(Source.from_bytes(parent, name, bytes(data)), opts)
    except _MemberTooLarge as error:
        return [_skipped(parent, name, max(size or 0, error.size), "larger than --max-member-mb")]
    except Exception as error:
        return [_member_error(parent, name, size or 0, error)]


def _zip_name(info: zipfile.ZipInfo) -> str:
    # Without the UTF-8 flag names are cp437 by spec, but Russian Windows archivers write cp866.
    if info.flag_bits & 0x800:
        return info.filename
    try:
        fixed = info.filename.encode("cp437").decode("cp866")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return info.filename
    return fixed if re.search("[А-Яа-яЁё]", fixed) else info.filename


def scan_zip(src: Source, opts: Options, scan: ScanFn) -> list[Row]:
    rows: list[Row] = []
    opened = False
    try:
        with src.open() as f, zipfile.ZipFile(f) as zf:
            opened = True
            for info in zf.infolist():
                name = _zip_name(info)
                if info.is_dir() or name.endswith(("/", "\\")):
                    continue
                if is_junk(name):
                    rows.append(_skipped(src, name, info.file_size, "system metadata file"))
                elif info.flag_bits & 0x1:
                    rows.append(_skipped(src, name, info.file_size, "encrypted archive member"))
                elif stat.S_ISLNK(info.external_attr >> 16):
                    rows.append(_skipped(src, name, info.file_size, "symbolic link, target not read"))
                else:
                    rows += _scan_member(src, name, info.file_size, lambda: zf.open(info), opts, scan)
    except Exception as error:
        if not opened:
            raise
        rows.append(_archive_error(src, error))
    return rows


# Large members (for example a Google Vault mbox) go through a temporary file instead of memory.
SPILL_BYTES = 256 << 20


def _scan_spilled(parent: Source, name: str, stream, opts: Options, scan: ScanFn, *,
                  expected: int | None = None, initial: bytes | bytearray = b"") -> list[Row]:
    name = _member_name(name)
    with tempfile.TemporaryDirectory(prefix="token_counter_") as tmp:
        file = Path(tmp) / "member"
        actual = len(initial)
        with open(file, "wb") as f:
            f.write(initial)
            while chunk := stream.read(min(1 << 20, opts.max_member_bytes - actual + 1)):
                actual += len(chunk)
                if actual > opts.max_member_bytes:
                    raise _MemberTooLarge(actual)
                f.write(chunk)
        _check_size(actual, expected, opts)
        member = Source(path=f"{parent.path}!/{name}", name=os.path.basename(name), size=actual,
                        file=file, depth=parent.depth + 1, attachment=parent.attachment)
        return scan(member, opts)


def scan_tar(src: Source, opts: Options, scan: ScanFn) -> list[Row]:
    rows: list[Row] = []
    opened = False
    try:
        with src.open() as f, tarfile.open(fileobj=f, mode="r:*") as tf:
            opened = True
            for member in tf:
                if member.isdir():
                    continue
                if is_junk(member.name):
                    rows.append(_skipped(src, member.name, member.size, "system metadata file"))
                    continue
                if not member.isfile():
                    rows.append(_skipped(src, member.name, member.size, "link or special archive member, target not read"))
                    continue
                rows += _scan_member(src, member.name, member.size, lambda: tf.extractfile(member), opts, scan)
    except Exception as error:
        if not opened:
            raise
        rows.append(_archive_error(src, error))
    return rows


def scan_compressed(src: Source, opts: Options, scan: ScanFn, kind: str) -> list[Row]:
    """.gz / .bz2 / .xz: a compressed tarball, or a single compressed file (data.jsonl.gz)."""
    try:
        return scan_tar(src, opts, scan)
    except tarfile.ReadError:
        pass
    opener = {"gzip": gzip.open, "bzip2": bz2.open, "xz": lzma.open}[kind]
    name = os.path.splitext(src.name)[0] or "data"
    with src.open() as raw:
        return _scan_member(src, name, None, lambda: opener(raw), opts, scan)


def scan_7z(src: Source, opts: Options, scan: ScanFn) -> list[Row]:
    import py7zr

    rows: list[Row] = []
    opened = False
    try:
        with src.open() as f, py7zr.SevenZipFile(f, mode="r") as archive:
            opened = True
            members = [info for info in archive.list() if not info.is_directory]
            names = Counter(info.filename for info in members)
            # FileInfo in py7zr 0.21 omits link/type flags; ArchiveFile still exposes them.
            special_names = {info.filename for info in archive.files if _7z_is_special(info)}
            entries = [(info.filename, info.uncompressed, _7z_skip_reason(info, names, special_names, opts))
                       for info in members]
            targets = [name for name, _, reason in entries if reason is None]
            with tempfile.TemporaryDirectory(prefix="token_counter_") as tmp:
                extracted = False
                if targets and _7z_distinct_paths(targets):
                    try:
                        # One pass through a solid stream, using the targets API available in 0.21.
                        archive.extract(path=tmp, targets=targets)
                        extracted = True
                    except Exception:
                        # Partial files may not have passed CRC checks. Retry in fresh destinations.
                        pass
                for name, size, reason in entries:
                    if reason is not None:
                        rows.append(_skipped(src, name, size, reason))
                        continue
                    try:
                        if extracted:
                            rows += _scan_7z_file(src, name, size, Path(tmp), opts, scan)
                        else:
                            # Isolated retries preserve readable blocks after corruption or a password error.
                            with tempfile.TemporaryDirectory(prefix="token_counter_") as member_tmp:
                                archive.reset()
                                archive.extract(path=member_tmp, targets=[name])
                                rows += _scan_7z_file(src, name, size, Path(member_tmp), opts, scan)
                    except _MemberTooLarge as error:
                        rows.append(_skipped(src, name, error.size, "larger than --max-member-mb"))
                    except py7zr.PasswordRequired:
                        # needs_password() describes the whole archive; other blocks may still be readable.
                        rows.append(_skipped(src, name, size, "encrypted archive member"))
                    except Exception as error:
                        rows.append(_member_error(src, name, size, error))
    except Exception as error:
        if not opened:
            raise
        rows.append(_archive_error(src, error))
    return rows


def _7z_is_special(info) -> bool:
    return (getattr(info, "is_symlink", False) or getattr(info, "is_junction", False)
            or getattr(info, "is_socket", False) or not getattr(info, "is_file", True)
            or getattr(info, "st_fmt", None) not in (None, 0, stat.S_IFREG, stat.S_IFDIR))


def _7z_skip_reason(info, names: Counter[str], special_names: set[str], opts: Options) -> str | None:
    name = info.filename
    if is_junk(name):
        return "system metadata file"
    if info.uncompressed > opts.max_member_bytes:
        return "larger than --max-member-mb"
    if names[name] > 1:
        # Selecting a name would also extract any oversized or special namesake.
        return "duplicate archive member name: cannot safely select this entry"
    if name in special_names or _7z_is_special(info):
        return "link or special archive member, target not read"
    if not _safe_7z_name(name):
        return "unsafe archive member path"
    return None


def _7z_distinct_paths(names: list[str]) -> bool:
    """Keep aliases and file/directory conflicts in separate extraction destinations."""
    files: set[tuple[str, ...]] = set()
    directories: set[tuple[str, ...]] = set()
    for name in names:
        # Be conservative on filesystems that fold case, Unicode or trailing dots/spaces.
        parts = tuple(unicodedata.normalize("NFC", part).casefold().rstrip(" .")
                      for part in Path(name.replace("\\", "/")).parts)
        if not parts or parts in files or parts in directories:
            return False
        for length in range(1, len(parts)):
            prefix = parts[:length]
            if prefix in files:
                return False
            directories.add(prefix)
        files.add(parts)
    return True


def _scan_7z_file(parent: Source, name: str, size: int, root: Path, opts: Options, scan: ScanFn) -> list[Row]:
    root = root.resolve()
    file = root.joinpath(*name.replace("\\", "/").split("/"))
    if file.is_symlink() or not file.resolve().is_relative_to(root):
        return [_skipped(parent, name, size, "symbolic link, target not read")]
    actual = file.stat().st_size
    _check_size(actual, size, opts)
    child = Source(f"{parent.path}!/{_member_name(name)}", file.name, actual, file=file,
                   depth=parent.depth + 1, attachment=parent.attachment)
    return scan(child, opts)


def _safe_7z_name(name: str) -> bool:
    name = name.replace("\\", "/")
    return not (name.startswith("/") or PureWindowsPath(name).drive or ".." in name.split("/") or "\0" in name)


def scan_rar(src: Source, opts: Options, scan: ScanFn) -> list[Row]:
    import rarfile

    rows: list[Row] = []
    opened = False
    try:
        # Keep the original file path when available so local multi-volume backends can find adjacent parts.
        with src.open() as f, rarfile.RarFile(src.file if src.file is not None else f, errors="stop") as archive:
            opened = True
            for info in archive.infolist():
                name, size = info.filename, info.file_size
                if info.is_dir():
                    continue
                if is_junk(name):
                    rows.append(_skipped(src, name, size, "system metadata file"))
                elif info.needs_password():
                    rows.append(_skipped(src, name, size, "encrypted archive member"))
                elif info.is_symlink() or not info.is_file():
                    rows.append(_skipped(src, name, size, "link or special archive member, target not read"))
                else:
                    member_rows = _scan_member(src, name, size, lambda: archive.open(info), opts, scan)
                    for row in member_rows:
                        if row.error and "RarCannotExec" in row.note:
                            row.notes.append("RAR decompression backend unavailable; configure a local unrar/unar/7z "
                                             "executable in PATH on macOS/Windows; contents not counted")
                    rows += member_rows
            if message := archive.strerror():
                rows.append(_archive_error(src, ValueError(message)))
            elif not rows and archive.needs_password():
                rows.append(_archive_error(src, ValueError("encrypted RAR headers: member names unavailable")))
    except Exception as error:
        if not opened:
            raise
        rows.append(_archive_error(src, error))
    return rows


def _attachment_name(part, index: int) -> str:
    name = part.get_filename()
    if name:
        return name
    ext = mimetypes.guess_extension(part.get_content_type()) or ".bin"
    return f"part{index}{ext}"


def scan_eml(src: Source, opts: Options, scan: ScanFn, row: Row) -> list[Row]:
    """Headers and text bodies go into the e-mail row; attachments and inline images are scanned separately."""
    msg = email.message_from_bytes(src.read(), policy=email.policy.default)
    counter = TextCounter(opts)
    counter.feed("".join(f"{k}: {v}\n" for k, v in msg.items()))
    children: list[Row] = []
    for index, part in enumerate(msg.walk()):
        if part.is_multipart():
            continue
        is_text = part.get_content_maintype() == "text"
        if part.get_filename() or part.get_content_disposition() == "attachment" or not is_text:
            payload = part.get_payload(decode=True) or b""
            attachment = Source.from_bytes(src, _attachment_name(part, index), payload)
            attachment.attachment = True
            children += scan(attachment, opts)
            continue
        try:
            text = part.get_content()
        except (LookupError, ValueError):
            text = (part.get_payload(decode=True) or b"").decode("utf-8", "replace")
        counter.feed(text + "\n")
    counter.close()
    row.method = "e-mail headers and text (attachments as separate rows)"
    row.chars, row.text_tokens = counter.chars, counter.tokens
    content = TextCounter(opts, row=row)
    body = msg.get_body(preferencelist=("plain", "html"))
    if body is not None:
        try:
            feed_content(content, body.get_content())
        except (LookupError, ValueError):
            row.clean_counted = False
            row.notes.append("clean e-mail body could not be decoded")
    content.close()
    row.clean_chars, row.clean_text_tokens = content.chars, content.tokens
    return [row] + children


_MBOX_FROM = re.compile(rb"^From .*\r?\n", re.M)


def scan_mbox(src: Source, opts: Options, scan: ScanFn) -> list[Row]:
    if src.data is not None or not src.size:
        return _scan_mbox_data(src, src.read(), opts, scan)
    # A mailbox can be tens of GB: map it instead of reading, messages are copied out one at a time.
    with open(src.file, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
        return _scan_mbox_data(src, data, opts, scan)


def _scan_mbox_data(src: Source, data, opts: Options, scan: ScanFn) -> list[Row]:
    starts = [m.start() for m in _MBOX_FROM.finditer(data)] or [0]
    if starts[0] != 0:
        starts.insert(0, 0)
    rows: list[Row] = []
    for i, (a, b) in enumerate(zip(starts, starts[1:] + [len(data)]), 1):
        chunk = _MBOX_FROM.sub(b"", data[a:b], count=1)
        rows += scan(Source.from_bytes(src, f"{i:05d}.eml", chunk), opts)
    return rows


def scan_msg(src: Source, opts: Options, scan: ScanFn, row: Row) -> list[Row]:
    import extract_msg

    msg = extract_msg.openMsg(src.read())
    try:
        counter = TextCounter(opts)
        header = msg.header
        if header is not None and len(header):
            counter.feed(str(header))
        else:
            fields = {"From": msg.sender, "To": msg.to, "Cc": msg.cc, "Date": msg.date, "Subject": msg.subject}
            counter.feed("".join(f"{k}: {v}\n" for k, v in fields.items() if v))
        body = msg.body or ""
        counter.feed(body + "\n")
        children: list[Row] = []
        for i, att in enumerate(msg.attachments, 1):
            data = att.data
            name = getattr(att, "longFilename", None) or getattr(att, "shortFilename", None) or f"attachment{i}"
            if isinstance(data, bytes):
                attachment = Source.from_bytes(src, name, data)
                attachment.attachment = True
                children += scan(attachment, opts)
            else:
                row.notes.append(f"nested e-mail not parsed: {name}")
    finally:
        msg.close()
    counter.close()
    row.method = "Outlook e-mail headers and text (attachments as separate rows)"
    row.chars, row.text_tokens = counter.chars, counter.tokens
    content = TextCounter(opts, row=row)
    feed_content(content, body)
    content.close()
    row.clean_chars, row.clean_text_tokens = content.chars, content.tokens
    return [row] + children
