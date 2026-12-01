"""Local language identification and shares weighted by clean alphabetic characters."""

from __future__ import annotations

import re
from collections import Counter
from functools import lru_cache

MIN_LETTERS = 20
MIN_RELATIVE_DISTANCE = 0.2
MAX_FRAGMENT_CHARS = 1000
_BOUNDARY = re.compile(r"[\r\n]+|(?<=[.!?。！？])\s+")
_LINK = re.compile(r"(?:https?://|www\.)\S+|[\w.+-]+@[\w.-]+\.\w+", re.I)


@lru_cache(maxsize=1)
def detector():
    # The wheel includes all models. No downloads, APIs or telemetry are used.
    from lingua import LanguageDetectorBuilder

    return (LanguageDetectorBuilder.from_all_languages()
            .with_minimum_relative_distance(MIN_RELATIVE_DISTANCE).build())


@lru_cache(maxsize=1)
def language_names() -> dict[str, str]:
    from lingua import Language

    return {language.iso_code_639_1.name.lower(): language.name.title() for language in Language.all()}


def letters(text: str) -> int:
    return sum(character.isalpha() for character in text)


class LanguageCounter:
    """Stream sentences/lines, segment mixed text, and retain uncertain letters as unknown."""

    def __init__(self) -> None:
        self.counts: Counter[str] = Counter()
        self._pending = ""

    def feed(self, text: str) -> None:
        parts = _BOUNDARY.split(self._pending + text)
        for part in parts[:-1]:
            self._consume(part, final=True)
        self._pending = self._consume(parts[-1], final=False)

    def _consume(self, text: str, *, final: bool) -> str:
        while len(text) > MAX_FRAGMENT_CHARS:
            cut = text.rfind(" ", MAX_FRAGMENT_CHARS // 2, MAX_FRAGMENT_CHARS + 1)
            if cut < 0:
                cut = MAX_FRAGMENT_CHARS
            self._classify(text[:cut])
            text = text[cut:]
        if final:
            self._classify(text)
            return ""
        return text

    def _classify(self, text: str) -> None:
        text = _LINK.sub(" ", text)
        total = letters(text)
        if not total:
            return
        if total < MIN_LETTERS:
            self.counts["unknown"] += total
            return
        model = detector()
        assigned = 0
        for result in model.detect_multiple_languages_of(text):
            fragment = text[result.start_index:result.end_index]
            weight = letters(fragment)
            language = model.detect_language_of(fragment) if weight >= MIN_LETTERS else None
            code = language.iso_code_639_1.name.lower() if language else "unknown"
            self.counts[code] += weight
            assigned += weight
        # The segmenter may leave unclassified text between its returned spans.
        self.counts["unknown"] += total - assigned

    def close(self) -> dict[str, int]:
        self._consume(self._pending, final=True)
        self._pending = ""
        return {code: count for code, count in self.counts.items() if count}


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
            "basis": "Alphabetic characters of clean text including text attachments; links and email addresses "
                     "excluded. Lines/sentences split into bounded fragments, then Lingua segments mixed text. "
                     "Short or ambiguous segments are unknown; unknown letters remain in the denominator. "
                     "Includes duplicate files. Shares describe predicted text volume, not model confidence.",
            "local_only": True}
