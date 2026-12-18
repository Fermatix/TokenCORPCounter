"""Local language identification and shares weighted by clean alphabetic characters."""

from __future__ import annotations

import hashlib
import re
import threading
import unicodedata
from collections import Counter, OrderedDict
from contextlib import contextmanager
from functools import lru_cache

MIN_LETTERS = 20
MIN_RELATIVE_DISTANCE = 0.2
MIN_CONFIDENCE = 0.5
MAX_FRAGMENT_CHARS = 1000
MAX_CONTEXT_CHARS = 400
# Fragments are detected in batches on all cores; a batch holds at most ~1.4 MB of text.
BATCH_FRAGMENTS = 1024
# Decisions of repeated fragments (signatures, quoted replies, bot messages) are reused.
CACHE_FRAGMENTS = 100_000
# Parallel scores can differ from one-by-one scores in the last bits; a score this close to a
# threshold is recomputed one by one, so every decision equals the sequential one exactly.
_THRESHOLD_EPSILON = 1e-9
_BOUNDARY = re.compile(r"[\r\n]+|(?<=[.!?。！？])\s+")
_LINK = re.compile(r"(?:https?://|www\.)\S+|[\w.+-]+@[\w.-]+\.\w+", re.I)
_SLACK_LINK = re.compile(r"<(?:https?://|mailto:)[^>|]+(?:\|([^>]+))?>", re.I)
_MARKUP = re.compile(r"<[@#!][^>]+>|:[a-zA-Z0-9_+-]+:|\[[A-Z][A-Z_ ]+\]")
_PATH = re.compile(r"\b[\w.-]+(?:[/\\][\w.-]+)+\b|\b[A-Za-z_]\w*(?:\.\w+)+\b")
_TOKEN = re.compile(r"\b[\w/+\-]+\b")
_CAMEL = re.compile(r"[a-z][A-Z]")
_HEX = re.compile(r"[a-fA-F0-9]{16,}")
_CODE_FORMATS = frozenset((
    "py pyi pyw js jsx mjs cjs ts tsx kt kts java c cc cpp cxx h hh hpp hxx go rs cs php rb r "
    "scala swift m mm lua sh bash zsh fish ps1 sql css scss sass less vue svelte dart ex exs "
    "erl hrl clj cljs groovy gradle fs fsx asm s pl pm patch diff proto cmake"
).split())


@lru_cache(maxsize=1)
def detector():
    # The wheel includes all models. No downloads, APIs or telemetry are used.
    from lingua import LanguageDetectorBuilder

    return (LanguageDetectorBuilder.from_all_languages()
            .with_minimum_relative_distance(MIN_RELATIVE_DISTANCE).build())


@lru_cache(maxsize=1)
def language_names() -> dict[str, str]:
    from lingua import Language

    # Language.all() is a set: sort so reports list languages in the same order on every run.
    return dict(sorted((language.iso_code_639_1.name.lower(), language.name.title())
                       for language in Language.all()))


def letters(text: str) -> int:
    return sum(map(str.isalpha, text))


_CODES: dict = {}  # Language -> one shared code string, so rows do not keep their own copies


def _decision(scores) -> str:
    if (scores and scores[0].value >= MIN_CONFIDENCE
            and (len(scores) == 1 or scores[0].value - scores[1].value >= MIN_RELATIVE_DISTANCE)):
        language = scores[0].language
        code = _CODES.get(language)
        if code is None:
            code = _CODES[language] = language.iso_code_639_1.name.lower()
        return code
    return "unknown"


def _near_threshold(scores) -> bool:
    return bool(scores) and (abs(scores[0].value - MIN_CONFIDENCE) < _THRESHOLD_EPSILON or (
        len(scores) > 1 and abs(scores[0].value - scores[1].value - MIN_RELATIVE_DISTANCE) < _THRESHOLD_EPSILON))


def _prose_token(match) -> str:
    token = match[0]
    technical = ("_" in token or _CAMEL.search(token)
                 or any(map(str.isdigit, token))
                 or _HEX.fullmatch(token)
                 or (len(token) >= 40 and token.isascii()
                     and (not token.islower() or "/" in token or "+" in token)))
    return " " if technical else token


_local = threading.local()


def _cache() -> OrderedDict[bytes, str]:
    cache = getattr(_local, "cache", None)
    if cache is None:
        cache = _local.cache = OrderedDict()
    return cache


def _detect(texts: list[str]) -> list[str]:
    """Language codes of texts: cached, on all cores, with the same decisions as one-by-one detection."""
    cache = _cache()
    keys = [hashlib.blake2b(text.encode("utf-8", "surrogatepass"), digest_size=16).digest() for text in texts]
    known = {key: cache[key] for key in keys if key in cache}
    missing = {key: text for key, text in zip(keys, texts) if key not in known}
    if missing:
        todo = list(missing.values())
        scores = (detector().compute_language_confidence_values_in_parallel(todo) if len(todo) > 1
                  else [detector().compute_language_confidence_values(todo[0])])
        for key, text, values in zip(missing, todo, scores):
            if _near_threshold(values):
                values = detector().compute_language_confidence_values(text)
            known[key] = cache[key] = _decision(values)
            if len(cache) > CACHE_FRAGMENTS:
                cache.popitem(last=False)
    return [known[key] for key in keys]


def _batch() -> list:
    batch = getattr(_local, "batch", None)
    if batch is None:
        batch = _local.batch = []
        _local.owners = {}
        _local.depth = 0
    return batch


def flush() -> None:
    """Detect every queued fragment of this thread and complete the counters that queued them."""
    batch = _batch()
    if not batch:
        return
    for (_, slot), code in zip(batch, _detect([text for text, _ in batch])):
        slot[0] = code
    owners = list(_local.owners.values())
    batch.clear()
    _local.owners.clear()
    for owner in owners:
        owner._drain()


@contextmanager
def batched():
    """Defer detection until the outermost block ends, so one batch spans all rows of a file."""
    _batch()
    _local.depth += 1
    try:
        yield
    finally:
        _local.depth -= 1
        if not _local.depth:
            flush()


class LanguageCounter:
    """Analyze prose with bounded context; code and identifiers are not natural languages."""

    def __init__(self, *, path: str = "", fmt: str = "") -> None:
        self.counts: dict[str, int] = {}
        # [code, letters] per fragment in order; code is None until its batch is detected.
        self._queue: list[list] = []
        self.excluded_letters = 0
        self._pending = ""
        self._context = ""
        self._context_script = ""
        name = path.replace("\\", "/").rsplit("/", 1)[-1].lower()
        self._code = fmt.lower().lstrip(".") in _CODE_FORMATS or name in {
            "makefile", "dockerfile", "cmakelists.txt", "jenkinsfile",
        }
        self._figma_labels = name == "text_layers.txt"

    def feed(self, text: str) -> None:
        if self._code:
            self.exclude(text)
            return
        parts = _BOUNDARY.split(self._pending + text)
        for part in parts[:-1]:
            self._consume(part, final=True)
        self._pending = self._consume(parts[-1], final=False)

    def _consume(self, text: str, *, final: bool) -> str:
        while len(text) > MAX_FRAGMENT_CHARS:
            cut = text.rfind(" ", MAX_FRAGMENT_CHARS // 2, MAX_FRAGMENT_CHARS + 1)
            if cut < 0:
                cut = MAX_FRAGMENT_CHARS
            self._accept(text[:cut])
            text = text[cut:]
        if final:
            self._accept(text)
            return ""
        return text

    def exclude(self, text: str) -> None:
        self.excluded_letters += letters(text)

    def _accept(self, text: str) -> None:
        original = letters(text)
        if self._figma_labels:
            text = re.sub(r"^\s*\[[^\]\r\n]*\]\s*", "", text)
        text = _SLACK_LINK.sub(lambda m: m[1] or " ", text)
        text = _LINK.sub(" ", text)
        text = _MARKUP.sub(" ", text)
        text = _PATH.sub(" ", text)

        text = _TOKEN.sub(_prose_token, text)
        self.excluded_letters += original - letters(text)
        for script, fragment in _script_runs(text):
            weight = letters(fragment)
            if not weight:
                continue
            if weight >= MIN_LETTERS:
                self._flush_context()
                self._classify(fragment)
            else:
                if self._context_script != script:
                    self._flush_context()
                self._context_script = script
                self._context += " " + fragment
                if len(self._context) >= MAX_CONTEXT_CHARS:
                    self._flush_context()

    def _classify(self, text: str) -> None:
        weight = letters(text)
        if not weight:
            return
        slot = ["unknown", weight]
        self._queue.append(slot)
        if weight >= MIN_LETTERS:
            slot[0] = None
            batch = _batch()
            batch.append((text, slot))
            _local.owners[id(self)] = self
            if len(batch) >= BATCH_FRAGMENTS:
                flush()

    def _drain(self) -> None:
        # Fragments are added in their original order, so the codes keep the same order as before.
        for code, weight in self._queue:
            self.counts[code] = self.counts.get(code, 0) + weight
        self._queue.clear()

    def _flush_context(self) -> None:
        self._classify(self._context)
        self._context = self._context_script = ""

    def close(self) -> dict[str, int]:
        """Letters per language. Inside batched() the dict is completed when the block ends."""
        self._consume(self._pending, final=True)
        self._pending = ""
        self._flush_context()
        if any(code is None for code, _ in self._queue):
            if _local.depth:
                return self.counts
            flush()
        self._drain()
        return self.counts


@lru_cache(maxsize=4096)
def _script(character: str) -> str:
    name = unicodedata.name(character, "")
    # Kanji, kana and Han characters need joint context to distinguish Japanese
    # from Chinese, rather than misclassifying each Japanese kanji as Chinese.
    if name.startswith(("CJK", "HIRAGANA", "KATAKANA", "IDEOGRAPHIC")):
        return "CJK"
    return name.split(" ", 1)[0]


class _ScriptMarks(dict):
    """str.translate table: a letter becomes a private-use mark of its script, anything else NUL."""

    def __init__(self) -> None:
        super().__init__()
        self.names: list[str] = []
        self._marks: dict[str, str] = {}

    def __missing__(self, code: int) -> str:
        character = chr(code)
        mark = "\0"
        if character.isalpha():
            script = _script(character)
            mark = self._marks.get(script)
            if mark is None:
                mark = self._marks[script] = chr(0xE000 + len(self.names))
                self.names.append(script)
        self[code] = mark
        return mark


_SCRIPT_MARKS = _ScriptMarks()
# A run starts at the first letter of a new script and continues over letters of the same
# script and over non-letters, like a character-by-character scan.
_SCRIPT_RUN = re.compile(r"([\ue000-\uf8ff])(?:\1|\0)*")


def _script_runs(text: str):
    # The character-by-character rule applied to whole same-script runs found in C.
    start, previous = 0, ""
    for match in _SCRIPT_RUN.finditer(text.translate(_SCRIPT_MARKS)):
        script = _SCRIPT_MARKS.names[ord(match[1]) - 0xE000]
        if previous and script != previous:
            yield previous, text[start:match.start()]
            start = match.start()
        previous = script
    if previous:
        yield previous, text[start:]


def columns(rows) -> list[str]:
    codes = {code for row in rows for code in (row.language_counts or {})}
    return ["language_letters", *[f"{code}_percent" for code in sorted(codes - {"unknown"})], "unknown_percent"]


def record(counts: dict[str, int], language_columns: list[str]) -> dict:
    total = sum(counts.values())
    return {"language_letters": total, **{
        column: round(100 * counts.get(column.removesuffix("_percent"), 0) / total, 6) if total else 0.0
        for column in language_columns if column.endswith("_percent")
    }}


def totals(rows) -> list[dict]:
    counts: Counter[str] = Counter()
    for row in rows:
        counts.update(row.language_counts or {})
    total = sum(counts.values())
    names = language_names()
    return [{"language": code, "name": names.get(code, "Unknown"), "letters": weight,
             "percent": round(100 * weight / total, 6)}
            for code, weight in sorted(counts.items(), key=lambda item: (-item[1], item[0])) if weight]


def metadata() -> dict:
    from importlib.metadata import version

    return {"detector": "lingua-language-detector", "version": version("lingua-language-detector"),
            "supported_languages": language_names(), "minimum_letters": MIN_LETTERS,
            "minimum_relative_distance": MIN_RELATIVE_DISTANCE, "max_fragment_chars": MAX_FRAGMENT_CHARS,
            "basis": "Alphabetic characters of clean prose including text attachments. Source code/diffs "
                     "(including comments and strings), fenced/inline Markdown code, links, email addresses, "
                     "identifiers and placeholders are excluded. Figma layer prefixes are excluded. "
                     "Script changes separate mixed text; adjacent short labels in the same script share bounded "
                     f"context (up to {MAX_CONTEXT_CHARS} chars). Minimum top Lingua score: {MIN_CONFIDENCE}; "
                     "scores are not calibrated probabilities. Short or ambiguous prose is unknown and remains "
                     "in the denominator. Includes duplicate files. Shares describe predicted prose volume, "
                     "not model confidence.",
            "local_only": True}
