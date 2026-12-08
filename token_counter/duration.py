"""Audio/video duration from container headers, without decoding any frames.

Order: mutagen (MP4/MOV/M4A/3GP incl. moov at the end, MP3, Ogg/Opus, FLAC, WAV, AIFF, ASF/WMV),
own header readers for Matroska/WebM and AVI, then ffprobe for files on disk when it is installed.
Every reader seeks within the Source (file or in-memory member), so zip/mbox members work the same.
"""

from __future__ import annotations

import io
import shutil
import struct
import subprocess
from typing import BinaryIO

from .core import Source

# mutagen raises its own error types for damaged/unknown files; anything else is a bug worth reporting.
_MAX_SECONDS = 7 * 24 * 3600


def media_duration(src: Source) -> tuple[float | None, str]:
    """Seconds and the reader used; (None, reason) when no header gave a duration."""
    reasons = []
    for name, reader in (("mutagen", _mutagen), ("matroska", _matroska), ("avi", _avi)):
        try:
            with src.open() as f:
                seconds = reader(f)
        except ImportError:
            reasons.append(f"{name}: not installed")
            continue
        except Exception:
            seconds = None
        if seconds and 0 < seconds < _MAX_SECONDS:
            return float(seconds), name
    if src.file is not None and shutil.which("ffprobe"):
        seconds = _ffprobe(str(src.file))
        if seconds and 0 < seconds < _MAX_SECONDS:
            return seconds, "ffprobe"
    return None, "; ".join(reasons) or "no duration in header"


def _mutagen(f: BinaryIO) -> float | None:
    import mutagen

    info = getattr(mutagen.File(f), "info", None)
    return getattr(info, "length", None)


def _ffprobe(path: str) -> float | None:
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                             capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL).stdout
        return float(out.strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


# --- Matroska / WebM: EBML Segment > Info > Duration (float) * TimecodeScale (ns, default 1 ms) ---

_SEGMENT, _INFO, _CLUSTER = 0x18538067, 0x1549A966, 0x1F43B675
_DURATION, _TIMECODE_SCALE = 0x4489, 0x2AD7B1


def _vint(f: BinaryIO, keep_marker: bool) -> int | None:
    first = f.read(1)
    if not first:
        return None
    b = first[0]
    length = 1
    while length <= 8 and not b & (0x80 >> (length - 1)):
        length += 1
    if length > 8:
        raise ValueError("bad EBML vint")
    value = b if keep_marker else b & (0xFF >> length)
    for c in f.read(length - 1):
        value = (value << 8) | c
    return value


def _matroska(f: BinaryIO) -> float | None:
    if f.read(4) != b"\x1a\x45\xdf\xa3":
        return None
    f.seek(_vint(f, False), io.SEEK_CUR)  # skip EBML header body
    if _vint(f, True) != _SEGMENT:
        return None
    _vint(f, False)
    scale, duration = 1_000_000, None
    for _ in range(64):  # Info comes before the first Cluster; give up after a few top-level elements
        eid, size = _vint(f, True), _vint(f, False)
        if eid is None or size is None or eid == _CLUSTER:
            break
        if eid != _INFO:
            f.seek(size, io.SEEK_CUR)
            continue
        body = io.BytesIO(f.read(size))
        while (sub := _vint(body, True)) is not None:
            n = _vint(body, False)
            data = body.read(n)
            if sub == _DURATION:
                duration = struct.unpack(">f" if n == 4 else ">d", data)[0]
            elif sub == _TIMECODE_SCALE:
                scale = int.from_bytes(data, "big")
        break
    return duration * scale / 1e9 if duration else None


# --- AVI: RIFF 'AVI ' > LIST 'hdrl' > 'avih' (microseconds per frame, total frames) ---

def _avi(f: BinaryIO) -> float | None:
    head = f.read(12 + 12 + 8 + 56)
    if head[:4] != b"RIFF" or head[8:12] != b"AVI " or head[24:28] != b"hdrl" or head[28:32] != b"avih":
        return None
    usec_per_frame = struct.unpack_from("<I", head, 32)[0]
    total_frames = struct.unpack_from("<I", head, 32 + 16)[0]
    return usec_per_frame * total_frames / 1e6 or None
