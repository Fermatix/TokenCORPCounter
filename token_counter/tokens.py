"""o200k_base token counting: exact for text of any size, plus GPT-4o image token estimate."""

from __future__ import annotations

import base64
import hashlib
import math
import os
import re
from fractions import Fraction
from pathlib import Path
from typing import BinaryIO

import tiktoken

from .core import Options, Row

ENCODING_NAME = "o200k_base"

# Text is encoded in chunks so a multi-gigabyte file never becomes one giant token list.
CHUNK_CHARS = 1 << 20

# Cut points where o200k_base pre-tokenization is guaranteed to start a new piece,
# so encoding the halves separately gives exactly the same token count:
#  - right after "\n" followed by a non-space char other than "/" (punctuation pieces absorb "[\r\n/]*");
#  - between a letter/digit and a space or ASCII punctuation other than "'" (contractions glue to letters).
_NEWLINE_CUT = re.compile(r"\n(?=[^\s/])")
_PUNCT_CUT = re.compile(r"[^\W_](?=[ !-&(-/:-@\[-`{-~])")

_encoding: tiktoken.Encoding | None = None
_VOCABULARY_URL = "https://openaipublic.blob.core.windows.net/encodings/o200k_base.tiktoken"
_VOCABULARY_HASH = "446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d"


def _cache_dir() -> str:
    """tiktoken's cache folder; a persistent one by default, because the OS purges the temp folder."""
    if "TIKTOKEN_CACHE_DIR" not in os.environ and "DATA_GYM_CACHE_DIR" not in os.environ:
        os.environ["TIKTOKEN_CACHE_DIR"] = str(Path.home() / ".cache" / "tiktoken")
    return os.environ.get("TIKTOKEN_CACHE_DIR", os.environ.get("DATA_GYM_CACHE_DIR", ""))


def prepare_encoding() -> None:
    """Explicit setup step: allow tiktoken to download its public vocabulary."""
    _cache_dir()
    tiktoken.get_encoding(ENCODING_NAME)


def encoding() -> tiktoken.Encoding:
    global _encoding
    if _encoding is None:
        # Check the same cache and hash as tiktoken before calling it: otherwise
        # a missing/corrupt cache would silently trigger an HTTP request.
        cache_dir = _cache_dir()
        cache_key = hashlib.sha1(_VOCABULARY_URL.encode()).hexdigest()
        cache = Path(cache_dir) / cache_key
        if not cache_dir or not cache.is_file() or hashlib.sha256(cache.read_bytes()).hexdigest() != _VOCABULARY_HASH:
            raise RuntimeError("Local tokenizer vocabulary is missing or invalid. Run make setup with internet "
                               "access first. Analysis never downloads it automatically.")
        _encoding = tiktoken.get_encoding(ENCODING_NAME)
    return _encoding


def _cut_point(text: str, start: int, end: int) -> int:
    """Best exact cut in text[start:end], preferring the far half; falls back to `end`."""
    for lo in (start + (end - start) // 2, start):
        for rx in (_NEWLINE_CUT, _PUNCT_CUT):
            last = None
            for last in rx.finditer(text, lo, end):
                pass
            if last is not None and last.end() > start:
                return last.end()
    # Pathological input (e.g. megabytes of one letter): an inexact cut costs at most a token.
    return end


class TextCounter:
    """Incremental token counter: feed text in arbitrary pieces, get the exact total."""

    def __init__(self, opts: Options | None = None, *, row: Row | None = None) -> None:
        self.tokens = 0
        self.chars = 0
        self._parts: list[str] = []
        self._pending = 0
        self._count_tokens = not (opts and opts.languages_only)
        self._row = row
        self._languages = None
        if opts and opts.languages and row is not None:
            from .languages import LanguageCounter

            self._languages = LanguageCounter(path=row.path, fmt=row.fmt)

    def feed(self, text: str, *, language_text: str | None = None) -> None:
        if not text:
            return
        self.chars += len(text)
        if self._languages is not None:
            if language_text is not None:
                from .languages import letters

                self._languages.excluded_letters += letters(text) - letters(language_text)
            self._languages.feed(text if language_text is None else language_text + "\n")
        if not self._count_tokens:
            return
        self._parts.append(text)
        self._pending += len(text)
        if self._pending <= CHUNK_CHARS:
            # JSON fields and table rows arrive in small pieces. Avoid copying
            # the entire pending megabyte on each field.
            if len(self._parts) >= 8192:
                self._parts = ["".join(self._parts)]
            return
        buf = "".join(self._parts)
        start = 0
        enc = encoding()
        while len(buf) - start > CHUNK_CHARS:
            cut = _cut_point(buf, start, start + CHUNK_CHARS)
            self.tokens += len(enc.encode_ordinary(buf[start:cut]))
            start = cut
        tail = buf[start:]
        self._parts = [tail] if tail else []
        self._pending = len(tail)

    def close(self) -> int:
        if self._languages is not None:
            self._row.language_counts = self._languages.close()
            self._row.language_excluded_letters = self._languages.excluded_letters
        if self._parts:
            self.tokens += len(encoding().encode_ordinary("".join(self._parts)))
            self._parts.clear()
            self._pending = 0
        return self.tokens


def count_text(text: str) -> int:
    counter = TextCounter()
    counter.feed(text)
    return counter.close()


def count_base64(stream: BinaryIO, block: int = 3 * (1 << 20)) -> tuple[int, int]:
    """Tokens and chars of the file's bytes encoded as base64 (how binaries travel inside JSON/API payloads)."""
    counter = TextCounter()
    while data := stream.read(block):
        # Blocks are multiples of 3 bytes, so concatenated encodings equal the whole-file encoding.
        while len(data) % 3 and (more := stream.read(3 - len(data) % 3)):
            data += more
        counter.feed(base64.b64encode(data).decode("ascii"))
    counter.close()
    return counter.tokens, counter.chars


def image_tokens(width: int, height: int, detail: str = "high") -> int:
    """GPT-4o estimate: 85 base + 170 per 512px tile; no OCR or content multiplier.

    https://developers.openai.com/api/docs/guides/images-vision#calculating-costs
    """
    if detail not in {"low", "high"}:
        raise ValueError(f"unsupported image detail: {detail}")
    if width <= 0 or height <= 0:
        raise ValueError("image dimensions must be positive")
    if detail == "low":
        return 85
    # Exact ratios avoid an extra tile from floating-point drift at 512px boundaries.
    scale = min(Fraction(1), Fraction(2048, max(width, height)))
    w, h = width * scale, height * scale
    if min(w, h) > 768:
        scale = Fraction(768) / min(w, h)
        w, h = math.floor(w * scale), math.floor(h * scale)
    return 85 + 170 * math.ceil(w / 512) * math.ceil(h / 512)
