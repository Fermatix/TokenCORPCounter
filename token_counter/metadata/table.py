"""Build the metadata table: one row per source from scanned file rows and their facts."""

from __future__ import annotations

import datetime as dt
import re
from collections import Counter, defaultdict

from ..core import Row
from ..tokens import ENCODING_NAME
from .extract import is_attachment
from .facts import Facts
from .schema import DATA_TYPES, ENTITY_COLUMNS, KEYS, SCHEMA, COLUMNS


def _languages(counts: Counter) -> str:
    total = sum(counts.values())
    if not total:
        return ""
    shares = [(code, 100 * n / total) for code, n in counts.items() if code != "unknown"]
    shares = [(code, share) for code, share in shares if share >= 1]
    shares.sort(key=lambda item: (-item[1], item[0]))
    return ", ".join(f"{code.upper()} {int(share + 0.5)}%" for code, share in shares)


def source_at(path: str, depth: int = 1) -> str:
    """Source of a row with ``depth`` path levels; an archive boundary ``!/`` counts as a level separator.

    depth=1 is the source of the ``sources`` sheet. A deeper source ends with ``/`` when it is a
    folder (or ``!/`` for a whole archive); a file with fewer levels is its own source.
    """
    if depth <= 1:
        from ..report import source_of

        return source_of(path)
    parts = re.split(r"(!/|/)", path.replace("\\", "/"))
    names, seps = parts[0::2], parts[1::2]
    if len(names) <= depth:
        return path
    return "".join(n + s for n, s in zip(names[:depth], seps[:depth]))


def build_rows(rows: list[Row], *, stage: str | None = None, languages_only: bool = False,
               depth: int = 1) -> list[dict]:
    groups: dict[str, list[Row]] = defaultdict(list)
    for row in rows:
        groups[source_at(row.path, depth)].append(row)
    table = []
    for source, members in groups.items():
        facts = Facts()
        record = dict.fromkeys(KEYS)
        record["source"] = source
        record["stage"] = stage or None
        languages: Counter = Counter()
        totals = Counter()
        has_languages = False
        for row in members:
            if row.meta is not None:
                facts.merge(row.meta)
            if row.method == "skipped" and "system metadata file" in row.notes:
                continue
            attachment = is_attachment(row.path, row.is_attachment)
            role = "attachment" if attachment else "base"
            totals[role + "_files"] += 1
            totals[role + "_bytes"] += row.size
            totals["total_bytes"] += row.size
            totals["read_errors"] += row.error
            totals["metadata_errors"] += bool(row.meta_error)
            totals["media_files"] += row.category == "media"
            totals["clean_tokens_with_attachments"] += row.clean_with_attachments
            totals["raw_tokens_with_attachments"] += row.dirty_with_attachments
            if not attachment:
                totals["clean_base_tokens"] += row.clean_text_tokens
                totals["raw_base_tokens"] += row.text_tokens
                totals["base_characters"] += row.chars
            if row.language_counts is not None:
                has_languages = True
                languages.update(row.language_counts)
        for key in ("total_bytes", "base_files", "attachment_files", "base_bytes", "attachment_bytes",
                    "read_errors", "metadata_errors", "media_files", "base_characters"):
            record[key] = totals[key]
        if not languages_only:
            for key in ("clean_tokens_with_attachments", "raw_tokens_with_attachments",
                        "clean_base_tokens", "raw_base_tokens"):
                record[key] = totals[key]
            record["tokenizer"] = ENCODING_NAME
        if has_languages:
            record["languages"] = _languages(languages)
        platforms = sorted(facts.platforms)
        record["platforms"] = ", ".join(platforms) or None
        types = list(dict.fromkeys(DATA_TYPES[p] for p in platforms if p in DATA_TYPES))
        record["data_type"] = ", ".join(types) or None
        if facts.partial:
            record["export_status"] = "partial"
        elif facts.complete:
            record["export_status"] = "complete"
        record["export_mode"] = ", ".join(sorted(facts.modes)) or None
        record["export_notes"] = "; ".join(facts.notes)[:1000] or None
        record["start_date"], record["end_date"] = facts.first, facts.last
        if facts.dated or facts.undated:
            record["dated_records"], record["undated_records"] = facts.dated, facts.undated
        for column, (entity, people) in ENTITY_COLUMNS.items():
            record[column] = facts.value(entity, single_platform=people)
        table.append(record)
    table.sort(key=lambda r: r["source"])
    return table


def payload(table: list[dict], *, stage: str | None, languages_only: bool) -> dict:
    """Self-describing JSON document for import elsewhere (for example a CRM)."""
    return {
        "schema": SCHEMA,
        "tool": "TokenCORPCounter",
        "generated_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat(),
        "tokenizer": None if languages_only else ENCODING_NAME,
        "stage": stage,
        "columns": [{"key": k, "label": label, "unit": unit, "group": group, "definition": text}
                    for k, label, unit, group, text in COLUMNS],
        "rows": table,
    }
