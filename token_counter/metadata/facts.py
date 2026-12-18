"""Per-file metadata facts that can be merged per source without double counting."""

from __future__ import annotations

import datetime as dt
import hashlib
import re
from collections import Counter
from dataclasses import dataclass, field

# Fixed entity vocabulary. Handlers may only record these entities, so the table
# stays the same for every platform.
ENTITIES = {
    # messengers
    "channel", "message", "thread", "reply", "message_author", "message_file",
    # task trackers
    "project", "task", "task_comment", "task_assignee", "task_author", "task_attachment",
    # documents and wikis
    "document", "doc_comment", "doc_author", "doc_attachment",
    # e-mail
    "email", "email_attachment",
    # CRM and support
    "conversation", "lead", "contact", "crm_activity",
}

_EPOCH_DIGITS = re.compile(r"\d{9,13}(?:\.\d+)?")
# Dates outside this window are treated as invalid (placeholders, zero timestamps, typos).
_MIN_DAY = dt.date(1990, 1, 1)
_MAX_DAY = dt.date(2100, 1, 1)


def to_day(value) -> dt.date | None:
    """Calendar date of a timestamp (UTC when the zone is known), or None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, (int, float)) or (isinstance(value, str) and _EPOCH_DIGITS.fullmatch(value)):
            number = float(value)
            if number >= 1e11:  # milliseconds
                number /= 1000
            moment = dt.datetime.fromtimestamp(number, dt.timezone.utc)
        elif isinstance(value, str):
            text = value.strip()
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
                day = dt.date.fromisoformat(text)
                return day if _MIN_DAY <= day < _MAX_DAY else None
            text = text.replace("Z", "+00:00")
            # Jira writes +0000 without a colon.
            text = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", text)
            moment = dt.datetime.fromisoformat(text)
        else:
            return None
    except (ValueError, OverflowError, OSError):
        return None
    # A time without a zone (Jira/Confluence XML, some e-mail clients) is taken as written:
    # the period is a calendar range, so an unknown offset moves a boundary by at most one day.
    day = moment.date() if moment.tzinfo is None else moment.astimezone(dt.timezone.utc).date()
    return day if _MIN_DAY <= day < _MAX_DAY else None


def _key(platform: str, entity: str, value) -> int:
    raw = f"{platform}\x1f{entity}\x1f{value}".encode("utf-8", "surrogatepass")
    return int.from_bytes(hashlib.blake2b(raw, digest_size=8).digest(), "big")


@dataclass(slots=True)
class Facts:
    """What one file contributes. Distinct values are kept as 64-bit hashes, never as text."""

    platforms: set[str] = field(default_factory=set)
    counts: Counter = field(default_factory=Counter)  # (platform, entity) -> records without an ID
    distinct: dict = field(default_factory=dict)  # (platform, entity) -> set of hashed IDs
    first: str | None = None  # earliest valid creation date, ISO
    last: str | None = None
    dated: int = 0  # records with a valid creation date
    undated: int = 0  # records whose creation date is missing or invalid
    notes: list[str] = field(default_factory=list)  # export gaps reported by the exporter
    partial: bool = False
    reports: dict = field(default_factory=dict)  # platform -> complete | partial | unchecked (exporter report)
    modes: set[str] = field(default_factory=set)  # exporter modes: quick, full
    _notes_seen: set[str] | None = field(default=None, init=False, repr=False, compare=False)

    # --- recording API for handlers ---

    def count(self, platform: str, entity: str, n: int = 1) -> None:
        self._check(platform, entity)
        # n=0 is kept: it marks an entity the format measures, so the table shows 0, not "not measured".
        self.counts[(platform, entity)] += n

    def unique(self, platform: str, entity: str, value) -> None:
        """Record one entity by ID; repeated IDs (also across files) are counted once."""
        self._check(platform, entity)
        if value is None or value == "" or isinstance(value, (dict, list, bool)):
            return
        self.distinct.setdefault((platform, entity), set()).add(_key(platform, entity, value))

    def record(self, platform: str, entity: str, value=None) -> None:
        """Unique by ID when there is one, otherwise a plain count."""
        if value is None or value == "" or isinstance(value, (dict, list, bool)):
            self.count(platform, entity)
        else:
            self.unique(platform, entity, value)

    def created(self, value) -> None:
        """Creation time of a content record; defines the data period."""
        day = to_day(value)
        if day is None:
            self.undated += 1
            return
        iso = day.isoformat()
        self.dated += 1
        self.first = iso if self.first is None or iso < self.first else self.first
        self.last = iso if self.last is None or iso > self.last else self.last

    def reported(self, platform: str, status: str) -> None:
        """Completeness that an exporter's own report states for one platform."""
        if status not in ("complete", "partial", "unchecked") or not platform:
            raise ValueError(f"unknown export status {status}")
        order = ("complete", "unchecked", "partial")  # the worst status of repeated reports wins
        old = self.reports.get(platform, "complete")
        self.reports[platform] = max(old, status, key=order.index)
        if status == "partial":
            self.partial = True

    def status(self) -> str | None:
        """partial if any gap; complete only if every recognized platform reported no gaps; else None."""
        if self.partial:
            return "partial"
        if self.reports and all(v == "complete" for v in self.reports.values()) \
                and self.platforms <= set(self.reports):
            return "complete"
        return None

    def gap(self, note: str) -> None:
        self.partial = True
        self._add_note(note)

    def _add_note(self, note: str) -> None:
        # Allocate the index only for files with gaps. Without a note limit, repeated
        # linear searches would make merging large incomplete exports quadratic.
        if self._notes_seen is None:
            self._notes_seen = set(self.notes)
        if note not in self._notes_seen:
            self._notes_seen.add(note)
            self.notes.append(note)

    def _check(self, platform: str, entity: str) -> None:
        if entity not in ENTITIES or not platform:
            raise ValueError(f"unknown metadata entity {platform}.{entity}")
        self.platforms.add(platform)

    # --- merging ---

    def merge(self, other: Facts) -> None:
        self.platforms |= other.platforms
        self.counts.update(other.counts)
        for key, values in other.distinct.items():
            self.distinct.setdefault(key, set()).update(values)
        for day in (other.first, other.last):
            if day is not None:
                self.first = day if self.first is None or day < self.first else self.first
                self.last = day if self.last is None or day > self.last else self.last
        self.dated += other.dated
        self.undated += other.undated
        for note in other.notes:
            self._add_note(note)
        self.partial |= other.partial
        for platform, status in other.reports.items():
            self.reported(platform, status)
        self.modes |= other.modes

    def value(self, entity: str, *, single_platform: bool = False) -> int | None:
        """Total for an entity across platforms; None when no platform measured it.

        With single_platform, counts of people (author IDs) are not added across platforms:
        one person has a different ID in each system.
        """
        platforms = {p for (p, e) in [*self.counts, *self.distinct] if e == entity}
        if not platforms or (single_platform and len(platforms) > 1):
            return None
        return sum(len(self.distinct.get((p, entity), ())) + self.counts.get((p, entity), 0) for p in platforms)

    def empty(self) -> bool:
        return not (self.platforms or self.dated or self.undated or self.notes or self.reports or self.modes)
