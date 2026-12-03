"""Local language identification and shares weighted by clean alphabetic characters."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from functools import lru_cache

MIN_LETTERS = 20
MIN_RELATIVE_DISTANCE = 0.2
MIN_CONFIDENCE = 0.5
MAX_FRAGMENT_CHARS = 1000
MAX_CONTEXT_CHARS = 400
_BOUNDARY = re.compile(r"[\r\n]+|(?<=[.!?。！？])\s+")
_LINK = re.compile(r"(?:https?://|www\.)\S+|[\w.+-]+@[\w.-]+\.\w+", re.I)
_SLACK_LINK = re.compile(r"<(?:https?://|mailto:)[^>|]+(?:\|([^>]+))?>", re.I)
_MARKUP = re.compile(r"<[@#!][^>]+>|:[a-zA-Z0-9_+-]+:|\[[A-Z][A-Z_ ]+\]")
_PATH = re.compile(r"\b[\w.-]+(?:[/\\][\w.-]+)+\b|\b[A-Za-z_]\w*(?:\.\w+)+\b")
_TOKEN = re.compile(r"\b[\w/+\-]+\b")
_CAMEL = re.compile(r"[a-z][A-Z]")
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

    return {language.iso_code_639_1.name.lower(): language.name.title() for language in Language.all()}


def letters(text: str) -> int:
    return sum(character.isalpha() for character in text)


class LanguageCounter:
    """Analyze prose with bounded context; code and identifiers are not natural languages."""

    def __init__(self, *, path: str = "", fmt: str = "") -> None:
        self.counts: Counter[str] = Counter()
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

        def prose_token(match):
            token = match[0]
            technical = ("_" in token or _CAMEL.search(token)
                         or any(ch.isdigit() for ch in token)
                         or bool(re.fullmatch(r"[a-fA-F0-9]{16,}", token))
                         or (len(token) >= 40 and token.isascii()
                             and (not token.islower() or "/" in token or "+" in token)))
            return " " if technical else token

        text = _TOKEN.sub(prose_token, text)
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
        code = "unknown"
        if weight >= MIN_LETTERS:
            scores = detector().compute_language_confidence_values(text)
            if (scores and scores[0].value >= MIN_CONFIDENCE
                    and (len(scores) == 1 or scores[0].value - scores[1].value >= MIN_RELATIVE_DISTANCE)):
                code = scores[0].language.iso_code_639_1.name.lower()
        self.counts[code] += weight

    def _flush_context(self) -> None:
        self._classify(self._context)
        self._context = self._context_script = ""

    def close(self) -> dict[str, int]:
        self._consume(self._pending, final=True)
        self._pending = ""
        self._flush_context()
        return {code: count for code, count in self.counts.items() if count}


@lru_cache(maxsize=4096)
def _script(character: str) -> str:
    name = unicodedata.name(character, "")
    # Kanji, kana and Han characters need joint context to distinguish Japanese
    # from Chinese, rather than misclassifying each Japanese kanji as Chinese.
    if name.startswith(("CJK", "HIRAGANA", "KATAKANA", "IDEOGRAPHIC")):
        return "CJK"
    return name.split(" ", 1)[0]


def _script_runs(text: str):
    start, previous = 0, ""
    for index, character in enumerate(text):
        if not character.isalpha():
            continue
        script = _script(character)
        if previous and script != previous:
            yield previous, text[start:index]
            start = index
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
