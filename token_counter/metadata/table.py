"""Build the metadata table: one row per source from scanned file rows and their facts."""

from __future__ import annotations

import datetime as dt
import re
from collections import Counter, defaultdict

from ..core import Row
from ..tokens import ENCODING_NAME
from .extract import is_attachment
from .facts import Facts
# Source names that mean recorded calls or their transcripts when no records are recognized.
_CALLS = re.compile(r"call|meeting|zoom|transcri|recording|звон|созвон|встреч|транскриб", re.I)

from .schema import DATA_TYPES, DOCUMENT_CATEGORIES, ENTITY_COLUMNS, KEYS, SCHEMA, COLUMNS, VIEWS


def _languages(counts: Counter) -> str | None:
    total = sum(counts.values())
    if not total:
        return None
    shares = [(code, 100 * n / total) for code, n in counts.items() if code != "unknown"]
    shares = [(code, share) for code, share in shares if share >= 1]
    shares.sort(key=lambda item: (-item[1], item[0]))
    return ", ".join(f"{code.upper()} {int(share + 0.5)}%" for code, share in shares) or None


def source_at(path: str, depth: int = 1) -> str:
    """Source of a report row when sources are cut ``depth`` levels deep.

    Levels are folders and archives (``!/`` is a level separator). depth=1 is the source of the
    ``sources`` sheet. Deeper, only folders and archives start a new source; a file above the cut
    stays with the folder or archive that contains it.
    """
    if depth <= 1:
        from ..report import source_of

        return source_of(path)
    parts = re.split(r"(!/|/)", path.replace("\\", "/"))
    names, seps = parts[0::2], parts[1::2]
    if len(names) == 1:
        return path
    level = min(depth, len(names) - 1)
    return "".join(n + s for n, s in zip(names[:level], seps[:level]))


def collect_facts(rows: list[Row], depth: int = 1, into: dict[str, Facts] | None = None) -> dict[str, Facts]:
    """Merge file facts per source and release them from the rows (keeps memory to one copy)."""
    into = {} if into is None else into
    for row in rows:
        if row.meta is not None:
            source = source_at(row.path, depth)
            found = into.get(source)
            if found is None:
                found = into[source] = Facts()
            found.merge(row.meta)
            row.meta = None
    return into


def build_rows(rows: list[Row], *, stage: str | None = None, languages_only: bool = False,
               depth: int = 1, facts: dict[str, Facts] | None = None) -> list[dict]:
    from ..report import mark_duplicates

    facts = collect_facts(rows, depth, facts)
    mark_duplicates(rows)  # clean counts exclude byte-identical copies, as on the sources sheet
    groups: dict[str, list[Row]] = defaultdict(list)
    for row in rows:
        groups[source_at(row.path, depth)].append(row)
    table = []
    for source, members in groups.items():
        found = facts.get(source) or Facts()
        record = dict.fromkeys(KEYS)
        record["source"] = source
        record["stage"] = stage or None
        languages: Counter = Counter()
        totals = Counter()
        has_languages = False
        for row in members:
            if row.method == "skipped" and "system metadata file" in row.notes:
                continue
            attachment = is_attachment(row.path, row.is_attachment, found.platforms)
            role = "attachment" if attachment else "base"
            totals[role + "_files"] += 1
            totals[role + "_bytes"] += row.size
            totals["total_bytes"] += row.size
            totals["read_errors"] += row.error
            totals["metadata_errors"] += bool(row.meta_error)
            totals["media_files"] += row.category == "media"
            totals["document_files"] += row.category in DOCUMENT_CATEGORIES
            totals["media_seconds"] += row.media_seconds
            totals["media_speech_tokens"] += row.media_speech_tokens
            duplicate = bool(row.duplicate_of)
            totals["clean_tokens_with_attachments"] += 0 if duplicate else row.clean_with_attachments
            totals["raw_tokens_with_attachments"] += row.dirty_with_attachments
            if not attachment:
                totals["clean_base_tokens"] += 0 if duplicate else row.clean_text_tokens
                totals["raw_base_tokens"] += row.text_tokens
                totals["base_characters"] += row.chars
            if row.language_counts is not None:
                has_languages = True
                languages.update(row.language_counts)
        for key in ("total_bytes", "base_files", "attachment_files", "base_bytes", "attachment_bytes",
                    "read_errors", "metadata_errors", "media_files", "document_files", "base_characters"):
            record[key] = totals[key]
        record["media_seconds"] = round(totals["media_seconds"], 1)
        if not languages_only:
            record["media_speech_tokens"] = totals["media_speech_tokens"]
        if not languages_only:
            for key in ("clean_tokens_with_attachments", "raw_tokens_with_attachments",
                        "clean_base_tokens", "raw_base_tokens"):
                record[key] = totals[key]
            record["tokenizer"] = ENCODING_NAME
        if has_languages:
            record["languages"] = _languages(languages)
        platforms = sorted(found.platforms)
        record["platforms"] = ", ".join(platforms) or None
        types = list(dict.fromkeys(DATA_TYPES[p] for p in platforms if p in DATA_TYPES))
        files = totals["base_files"] + totals["attachment_files"]
        if types:
            record["detected_by"] = "records"
        elif files:
            # No recognized records: the kinds of files decide.
            record["detected_by"] = "file types"
            if totals["media_files"] * 2 >= files or _CALLS.search(source):
                record["detected_by"] = "file types" if totals["media_files"] * 2 >= files else "source name"
                types = ["Calls & meetings"]
            elif totals["document_files"] * 2 >= files:
                types = ["Documents"]
            else:
                types = ["Files"]
        record["data_type"] = ", ".join(types) or None
        record["export_status"] = found.status()
        record["export_mode"] = ", ".join(sorted(found.modes)) or None
        record["export_notes"] = "; ".join(found.notes) or None
        record["start_date"], record["end_date"] = found.first, found.last
        if found.dated or found.undated:
            record["dated_records"], record["undated_records"] = found.dated, found.undated
        for column, (entity, people) in ENTITY_COLUMNS.items():
            record[column] = found.value(entity, single_platform=people)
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
        # Readable views by data type: sheet name -> columns (rows are selected by data type).
        "views": {name: columns for name, (_, columns) in VIEWS.items()},
    }
