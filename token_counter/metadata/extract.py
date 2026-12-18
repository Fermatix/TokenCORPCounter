"""Dispatch one scanned file to the first metadata handler that recognizes it.

A handler is ``handle(src, rel, facts) -> bool``. ``rel`` is the file path inside its
export: the part after the innermost archive, or the path below the source folder,
always with forward slashes. Return False to let the next handler try. A handler must
not raise for unexpected content: the dispatcher catches errors, records a note and
keeps the token count.
"""

from __future__ import annotations

import re
from typing import Callable

from ..core import Source
from .facts import Facts

Handler = Callable[[Source, str, Facts], bool]

# Attachment folders recognized everywhere.
_ATTACHMENT_FOLDERS = re.compile(r"(?:^|/)(?:attachments?|вложения)(?:/|$)")
# Exporter layouts that keep attachments elsewhere. They apply only to a source in which that
# platform was recognized: an ordinary folder named files/ is not an attachment folder.
# Used only for the metadata split of files and bytes; token sheets keep their own rule.
_EXPORTER_ATTACHMENTS = {
    "mattermost": re.compile(r"(?:^|/)files/[^/]+/[^/]+$|(?:^|/)inventory/emoji/"),
    "youtrack": re.compile(r"(?:^|/)(?:issues|articles)/[^/]+/files/"),
    "figma": re.compile(r"(?:^|/)files/[^/]+/(?:png|fills)/|(?:^|/)files/[^/]+/thumbnail$"),
    "trello": re.compile(r"(?:^|/)member/assets/"),
    "confluence": re.compile(r"(?:^|/)spaces/[^/]+/icon$"),
}
# Figma keeps its record files next to binaries in files/<fileKey>/.
_FIGMA_RECORDS = re.compile(
    r"(?:^|/)files/[^/]+/(?:document|renders|fills|comments|meta|components|component_sets|styles|"
    r"dev_resources|versions)\.jsonl$")


def inner_path(path: str) -> str:
    """Path of a report row inside its export, for matching exporter layouts."""
    path = path.replace("\\", "/")
    if "!/" in path:
        return path.rsplit("!/", 1)[1]
    return path.split("/", 1)[1] if "/" in path else path


def is_attachment(path: str, row_flag: bool, platforms: frozenset[str] | set[str] = frozenset()) -> bool:
    if row_flag:
        return True
    rel = inner_path(path).lower()
    if _ATTACHMENT_FOLDERS.search(rel):
        return True
    if _FIGMA_RECORDS.search(rel):
        return False
    return any(_EXPORTER_ATTACHMENTS[p].search(rel) for p in platforms if p in _EXPORTER_ATTACHMENTS)


def _handlers() -> list[Handler]:
    from . import dataexporter, legacy

    return [*dataexporter.HANDLERS, *legacy.HANDLERS]


_CACHE: list[Handler] | None = None


def extract(src: Source, kind: str) -> tuple[Facts | None, str]:
    """Facts for one file (or None when nothing was recognized) and an optional row note."""
    global _CACHE
    if kind in ("empty", "image", "media", "binary", "zip", "tar", "gzip", "bzip2", "xz", "7z", "rar", "mbox"):
        return None, ""
    if _CACHE is None:
        _CACHE = _handlers()
    rel = inner_path(src.path)
    for handler in _CACHE:
        facts = Facts()
        try:
            if handler(src, rel, facts):
                return (None if facts.empty() else facts), ""
        except Exception as error:  # noqa: BLE001 - metadata must never stop token counting
            text = str(error).strip() or type(error).__name__
            return None, f"metadata not parsed: {text[:160]}"
    return None, ""
