"""Report output: XLSX / CSV / JSON / Markdown files and a console summary."""

from __future__ import annotations

import csv
import json
from collections import Counter, defaultdict
from functools import lru_cache
from math import ceil
from pathlib import Path

from .core import Row
from . import languages
from .tokens import ENCODING_NAME

TOKEN_COLUMNS = ["clean_tokens", "dirty_tokens", "clean_attachment_text_tokens", "attachment_text_tokens",
                 "image_tokens", "attachment_tokens",
                 "clean_with_attachments", "dirty_with_attachments", "unique_clean_with_attachments", "duplicate_tokens",
                 # Speech estimate for audio/video; kept apart so the columns above stay comparable with old reports.
                 "media_seconds", "media_speech_tokens", "clean_with_attachments_speech",
                 "dirty_with_attachments_speech", "unique_clean_with_attachments_speech"]
FILE_COLUMNS = ["file", "category", "format", "size_bytes", "method", "is_attachment", "clean_chars", "chars",
                *TOKEN_COLUMNS, "images", "counted", "error", "clean_counted", "duplicate_of", "base64_tokens", "note"]
SUMMARY_COLUMNS = ["files", "attachment_files", "size_bytes", *TOKEN_COLUMNS, "images", "duplicate_files",
                   "errors", "clean_errors", "not_counted", "media_files", "media_no_duration", "text_tokens", "total_tokens"]
DEFINITIONS = {
    "clean_tokens": "Main text without export service fields, JSON keys, HTML/Markdown markup or document metadata. "
                    "Heuristic extraction; meaningful numbers and business fields remain. Attachments excluded. "
                    "Byte-identical copies within a source count once (see duplicate_of).",
    "dirty_tokens": "Main text with service fields and markup. JSON/text is counted verbatim; documents as extracted "
                    "text, tables and metadata. Attachments excluded.",
    "attachment_text_tokens": "Full extracted text of attachment files, including their service fields.",
    "clean_attachment_text_tokens": "Attachment text after removing service fields and markup. "
                                    "Byte-identical copies within a source count once.",
    "image_tokens": "GPT-4o vision estimate for standalone and embedded images: low=85; high=85+170 per "
                    "512px tile after fitting within 2048px and limiting the short side to 768px. "
                    "Round down the long side when limiting the short side. No enlargement. "
                    "Depends on dimensions/detail, not picture subject or byte size. "
                    "No OCR; only the first frame of an animated/multipage image is counted.",
    "base64_tokens": "o200k_base tokens in the locally encoded raw bytes of each reported file. "
                     "A separate string estimate, excluded from all text, image and attachment totals.",
    "attachment_tokens": "attachment_text_tokens + image_tokens. Image cost is added exactly once.",
    "clean_with_attachments": "clean_tokens + clean_attachment_text_tokens + image_tokens, "
                              "without byte-identical copies within each source.",
    "dirty_with_attachments": "dirty_tokens + attachment_tokens; the complete counted input, including duplicates.",
    "unique_clean_with_attachments": "Same as clean_with_attachments (kept for compatibility): byte-identical files "
                                     "within each source counted once. "
                                     "Compared within the same content type and main/attachment role. Different "
                                     "JSON/Markdown representations of the same records remain distinct.",
    "duplicate_tokens": "dirty_with_attachments belonging to byte-identical copies within the same source. "
                        "Already included in dirty_with_attachments; do not add again.",
    "media_seconds": "Audio/video duration in seconds read from the container header (no decoding). "
                     "Zero when the duration could not be read.",
    "media_speech_tokens": "Speech tokens of audio/video: media_seconds / 60 x --speech-tokens-per-minute "
                           "(default calibrated on transcripts of recorded calls).",
    "clean_with_attachments_speech": "clean_with_attachments + media_speech_tokens of non-duplicate files.",
    "dirty_with_attachments_speech": "dirty_with_attachments + media_speech_tokens.",
    "unique_clean_with_attachments_speech": "Same as clean_with_attachments_speech.",
    "media_files": "Number of audio/video files.",
    "media_no_duration": "Audio/video files whose duration could not be read.",
    "attachment_files": "Number of files classified as attachments, including unsupported attachments.",
    "duplicate_files": "Number of byte-identical copies within the source, content type and main/attachment role.",
    "is_attachment": "Attachment directories/archives and e-mail attachments (including nested files); "
                     "standalone images, media and opaque binaries are also attachments. Other documents are main content.",
    "errors": "Files whose content could not be read. Recovered XLS files are counted and carry a note.",
    "error": "True for a file read/parse error; False for unsupported or deliberately skipped content.",
    "clean_errors": "Files with a valid full text count whose clean content could not be parsed; clean count is zero.",
    "not_counted": "All files without a content count: read errors, unsupported binary/media, or explicitly skipped files.",
    "text_tokens": "Compatibility total: dirty_tokens + attachment_text_tokens.",
    "total_tokens": "Compatibility alias of dirty_with_attachments.",
    "language_letters": "Alphabetic characters in clean prose and text attachments, including unknown segments. "
                        "Source code/diffs, fenced/inline Markdown code, identifiers, placeholders, Figma layer "
                        "prefixes, URLs and email addresses excluded. Duplicates included; no OCR or transcription.",
    "unknown_percent": "Percent of language_letters in short or ambiguous segments. Included in the denominator.",
    "percent": "Share of all analyzed alphabetic characters, including unknown. Not model confidence.",
    "letters": "Alphabetic characters assigned to this language (or unknown).",
}


def _definition(column: str) -> str | None:
    if column in DEFINITIONS:
        return DEFINITIONS[column]
    if column.endswith("_percent"):
        return f"Percent of language_letters assigned to {column.removesuffix('_percent')} (ISO 639-1). " \
               "Weighted by letters, including unknown in the denominator; not model confidence."
    return None


def source_of(path: str) -> str:
    """Top-level folder ("Drive/") or file ("slack.zip") of a report path; archive members belong to their archive."""
    head, sep, _ = path.split("!/", 1)[0].partition("/")
    return head + sep


def _short_path(path: str) -> str:
    """Last directory and filename for the spreadsheet's file column."""
    if "!/" in path:
        archive, member = path.replace("\\", "/").split("!/", 1)
        # Preserve the hierarchy inside archives so every file can be located.
        return _short_path(archive) + "!/" + member
    parts = [part for part in path.replace("\\", "/").split("/") if part]
    return "/".join(parts[-2:])


_GROUP_KEYS = {"source": lambda row: source_of(row.path), "category": lambda row: row.category}


def mark_duplicates(rows: list[Row]) -> None:
    """Stable per-source deduplication; keep all rows and all verbatim totals."""
    seen: dict[tuple[str, str, str, bool], str] = {}
    for row in rows:
        row.duplicate_of = ""
        if row.checksum and row.size:
            key = (source_of(row.path), row.checksum, row.category, row.is_attachment)
            row.duplicate_of = seen.setdefault(key, row.path)
            if row.duplicate_of == row.path:
                row.duplicate_of = ""


def _token_record(row: Row) -> dict:
    # Clean counts exclude byte-identical copies; dirty counts keep every file verbatim.
    dup = bool(row.duplicate_of)
    return {
        "clean_tokens": 0 if dup else row.clean_tokens, "dirty_tokens": row.dirty_tokens,
        "clean_attachment_text_tokens": 0 if dup else row.clean_attachment_text_tokens,
        "attachment_text_tokens": row.attachment_text_tokens, "image_tokens": row.image_tokens,
        "attachment_tokens": row.attachment_tokens,
        "clean_with_attachments": 0 if dup else row.clean_with_attachments,
        "dirty_with_attachments": row.dirty_with_attachments,
        "unique_clean_with_attachments": 0 if dup else row.clean_with_attachments,
        "duplicate_tokens": row.total_tokens if dup else 0,
        "media_seconds": row.media_seconds, "media_speech_tokens": row.media_speech_tokens,
        "clean_with_attachments_speech": 0 if dup else row.clean_with_attachments_speech,
        "dirty_with_attachments_speech": row.dirty_with_attachments_speech,
        "unique_clean_with_attachments_speech": 0 if dup else row.clean_with_attachments_speech,
    }


def _file_record(row: Row, language_columns: list[str]) -> dict:
    return {
        "file": row.path, "category": row.category, "format": row.fmt, "size_bytes": row.size,
        "method": row.method, "chars": row.chars, "clean_chars": row.clean_chars, "images": row.images,
        **_token_record(row), "is_attachment": row.is_attachment, "counted": row.counted, "error": row.error,
        "clean_counted": row.clean_counted, "duplicate_of": row.duplicate_of,
        "base64_tokens": row.base64_tokens, "note": row.note,
        **(languages.record(row.language_counts or {}, language_columns) if language_columns else {}),
    }


def summarize(rows: list[Row], by: str, with_languages: bool | None = None) -> tuple[list[dict], dict]:
    """Totals per source or per category, heaviest first, plus the grand total."""
    group_key = _GROUP_KEYS[by]
    groups: dict[str, dict] = defaultdict(lambda: dict.fromkeys(SUMMARY_COLUMNS, 0))
    if with_languages is None:
        with_languages = any(row.language_counts is not None for row in rows)
    language_columns = languages.columns(rows) if with_languages else []
    language_counts: dict[str, Counter] = defaultdict(Counter)
    for row in rows:
        key = group_key(row)
        g = groups[key]
        if with_languages:
            language_counts[key].update(row.language_counts or {})
        g["files"] += 1
        g["attachment_files"] += row.is_attachment
        g["size_bytes"] += row.size
        g["text_tokens"] += row.text_tokens
        for key, value in _token_record(row).items():
            g[key] += value
        g["images"] += row.images
        g["total_tokens"] += row.total_tokens
        g["not_counted"] += not row.counted
        g["errors"] += row.error
        g["clean_errors"] += row.counted and not row.clean_counted
        g["duplicate_files"] += bool(row.duplicate_of)
        g["media_files"] += row.category == "media"
        g["media_no_duration"] += row.media_no_duration
    summary = [{by: k, **v, **(languages.record(language_counts[k], language_columns) if with_languages else {})}
               for k, v in sorted(groups.items(), key=lambda kv: -kv[1]["total_tokens"])]
    for s in summary:
        s["media_seconds"] = round(s["media_seconds"], 1)
    total = {by: "TOTAL", **{c: sum(s[c] for s in summary) for c in SUMMARY_COLUMNS}}
    total["media_seconds"] = round(total["media_seconds"], 1)
    if with_languages:
        combined: Counter = Counter()
        for counts in language_counts.values():
            combined.update(counts)
        total.update(languages.record(combined, language_columns))
    return summary, total


def _columns(with_base64: bool, language_columns: list[str], languages_only: bool) -> list[str]:
    return [c for c in FILE_COLUMNS if (with_base64 or c != "base64_tokens")
            and (not languages_only or c not in TOKEN_COLUMNS + ["base64_tokens"])] + language_columns


def _files_total(total: dict, language_columns: list[str]) -> dict:
    return {"file": "TOTAL", **{c: total[c] for c in ("size_bytes", "images", *TOKEN_COLUMNS, *language_columns)}}


def write_report(rows: list[Row], out: Path, with_base64: bool, *,
                 with_languages: bool | None = None, languages_only: bool = False, with_files: bool = True,
                 figma: list[dict] | None = None, metadata: dict | None = None) -> None:
    """``metadata`` is the corp-metadata-report/1 document (see token_counter.metadata.table)."""
    mark_duplicates(rows)
    if with_languages is None:
        with_languages = any(row.language_counts is not None for row in rows)
    language_columns = languages.columns(rows) if with_languages else []
    records = [_file_record(r, language_columns) for r in rows] if with_files else []
    sources = summarize(rows, "source", with_languages)
    categories = summarize(rows, "category", with_languages)
    columns = _columns(with_base64, language_columns, languages_only)
    summary_columns = [c for c in SUMMARY_COLUMNS if not languages_only or
                       c not in TOKEN_COLUMNS + ["text_tokens", "total_tokens"]] + language_columns
    language_table = languages.totals(rows) if with_languages else None
    language_method = languages.metadata() if with_languages else None
    definitions = {c: _definition(c) for c in dict.fromkeys([*columns, *summary_columns, "letters", "percent"])
                   if _definition(c)}
    suffix = out.suffix.lower()
    out.parent.mkdir(parents=True, exist_ok=True)
    if suffix == ".json":
        payload = {"encoding": None if languages_only else ENCODING_NAME, "definitions": definitions,
                   "total": {c: sources[1][c] for c in summary_columns},
                   "sources": [{c: s[c] for c in ["source", *summary_columns]} for s in sources[0]],
                   "categories": [{c: s[c] for c in ["category", *summary_columns]} for s in categories[0]],
                   "files": []}
        if with_files:
            for index, record in enumerate(records):
                records[index] = {c: record[c] for c in columns}
            payload["files"] = records
        if with_languages:
            payload.update(languages=language_table, language_method=language_method)
            for row, record in zip(rows, payload["files"]):
                record["language_counts"] = row.language_counts or {}
        if figma is not None:
            payload["figma"] = figma
        if metadata is not None:
            payload["metadata"] = metadata
        # Streamed: the same bytes as json.dumps without holding the whole document as one string.
        with out.open("w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
    elif suffix == ".md":
        text = _markdown(records if with_files else [], sources, categories, columns, summary_columns,
                         language_table, language_method, definitions, languages_only)
        if figma is not None:
            from .figma import FIGMA_COLUMNS, FIGMA_HEADERS

            text += "\n## Figma\n\n" + _md_table(FIGMA_HEADERS, [
                [r.get(c) if r.get(c) is not None else "неизвестно" for c in FIGMA_COLUMNS] for r in figma]) + "\n"
        if metadata is not None:
            from .metadata.schema import view_rows

            labels = {c["key"]: c["label"] for c in metadata["columns"]}
            for name, keys in metadata["views"].items():
                rows = view_rows(name, metadata["rows"])
                if rows:
                    text += f"\n## {name}\n\n" + _md_table([labels[k] for k in keys],
                                                         [[r[k] for k in keys] for r in rows]) + "\n"
            keys = [c["key"] for c in metadata["columns"]]
            text += f"\n## Metadata ({metadata['schema']})\n\n" + _md_table(
                keys, [[r[k] for k in keys] for r in metadata["rows"]]) + "\n"
        out.write_text(text, encoding="utf-8")
    elif suffix == ".xlsx":
        _write_xlsx(records if with_files else [], sources, categories, columns, summary_columns, out,
                    language_table, language_method, figma, _xlsx_metadata(metadata, out))
    else:
        # A CSV holds one table, so it gets the files; utf-8-sig so Excel opens non-ASCII paths correctly
        with out.open("w", newline="", encoding="utf-8-sig") as f:
            writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(records if with_files else [])
            writer.writerow(_files_total(sources[1], language_columns))
        if figma is not None:
            from .figma import FIGMA_COLUMNS

            # CSV has one table: keep all file rows and write Figma passports beside it.
            with out.with_name(out.stem + ".figma.csv").open("w", newline="", encoding="utf-8-sig") as f:
                writer = csv.DictWriter(f, fieldnames=FIGMA_COLUMNS, extrasaction="ignore")
                writer.writeheader()
                writer.writerows({**r, "people_count": r["people_count"] if r["people_count"] is not None
                                  else "неизвестно"} for r in figma)
        if metadata is not None:
            # CSV has one table: the metadata table is written beside it.
            with out.with_name(out.stem + ".metadata.csv").open("w", newline="", encoding="utf-8-sig") as f:
                writer = csv.DictWriter(f, fieldnames=[c["key"] for c in metadata["columns"]])
                writer.writeheader()
                writer.writerows(metadata["rows"])


def _xlsx_metadata(metadata: dict | None, out: Path) -> dict | None:
    """Preserve full metadata beside XLSX if export gaps exceed its cell length limit."""
    cell_limit = 32767
    if metadata is None or not any(len(r.get("export_notes") or "") > cell_limit for r in metadata["rows"]):
        return metadata
    full = out.with_name(out.stem + ".metadata.json")
    with full.open("w", encoding="utf-8") as stream:
        json.dump(metadata, stream, ensure_ascii=False, indent=2)
    marker = f"\n[Full export gaps: {full.name}]"
    records = []
    for record in metadata["rows"]:
        notes = record.get("export_notes") or ""
        if len(notes) > cell_limit:
            record = {**record, "export_notes": notes[:cell_limit - len(marker)] + marker}
        records.append(record)
    return {**metadata, "rows": records}


@lru_cache(maxsize=2)
def _xlsx_font(bold: bool):
    from openpyxl.styles import Font

    return Font(name="Arial", size=10, bold=bold)


def _append_xlsx(ws, values, header: bool = False, total: bool = False, columns=(), wrap: bool = False,
                 definitions: dict | None = None) -> None:
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.comments import Comment
    from openpyxl.styles import Alignment

    cells = []
    for index, value in enumerate(values):
        cell = WriteOnlyCell(ws, value=value)
        if isinstance(value, str):
            cell.data_type = "s"  # Paths and notes are literal data, even when they start with '='.
        cell.font = _xlsx_font(header or total)
        if wrap:
            cell.alignment = Alignment(wrap_text=True, vertical="top")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            column = columns[index] if columns else ""
            cell.number_format = '0.00"%"' if column.endswith("_percent") or column == "percent" else "#,##0"
        text = (definitions.get(value) if definitions is not None else _definition(value)) if header else None
        if text:
            cell.comment = Comment(text, "Token counter")
        cells.append(cell)
    ws.append(cells)


def _summary_sheet(ws, by: str, summary: list[dict], total: dict, summary_columns: list[str]) -> None:
    header = [by] + summary_columns
    ws.column_dimensions["A"].width = 40
    _append_xlsx(ws, header, header=True)
    for s in summary:
        _append_xlsx(ws, [s[c] for c in header], columns=header)
    _append_xlsx(ws, [total[c] for c in header], total=True, columns=header)


def _metadata_views(wb, metadata: dict) -> None:
    """One readable sheet per data type: only the sources of that type and the metrics that apply."""
    from openpyxl.utils import get_column_letter

    from .metadata.schema import view_rows

    columns = {c["key"]: c for c in metadata["columns"]}
    for name in metadata["views"]:
        rows = view_rows(name, metadata["rows"])
        if not rows:
            continue
        keys = metadata["views"][name]
        ws = wb.create_sheet(name)
        ws.freeze_panes = "B2"
        ws.column_dimensions["A"].width = 40
        for index in range(2, len(keys) + 1):
            ws.column_dimensions[get_column_letter(index)].width = 20
        labels = [columns[k]["label"] for k in keys]
        _append_xlsx(ws, labels, header=True,
                     definitions={columns[k]["label"]: columns[k]["definition"] for k in keys})
        for record in rows:
            _append_xlsx(ws, [record[k] for k in keys], columns=keys)
        ws.auto_filter.ref = f"A1:{get_column_letter(len(keys))}{len(rows) + 1}"


def _metadata_sheets(wb, metadata: dict) -> None:
    from openpyxl.utils import get_column_letter

    _metadata_views(wb, metadata)
    keys = [c["key"] for c in metadata["columns"]]
    ws = wb.create_sheet("metadata")
    ws.freeze_panes = "B2"
    ws.column_dimensions["A"].width = 40
    for index in range(2, len(keys) + 1):
        ws.column_dimensions[get_column_letter(index)].width = 18
    _append_xlsx(ws, keys, header=True, definitions={c["key"]: c["definition"] for c in metadata["columns"]})
    for record in metadata["rows"]:
        _append_xlsx(ws, [record[k] for k in keys], columns=keys)
    ws.auto_filter.ref = f"A1:{get_column_letter(len(keys))}{len(metadata['rows']) + 1}"
    ws = wb.create_sheet("metadata_columns")
    for column, width in zip("ABCDE", (30, 34, 10, 14, 100)):
        ws.column_dimensions[column].width = width
    _append_xlsx(ws, ["key", "label", "unit", "group", "definition"], header=True, definitions={})
    for c in metadata["columns"]:
        _append_xlsx(ws, [c["key"], c["label"], c["unit"], c["group"], c["definition"]])
    _append_xlsx(ws, [])
    for key in ("schema", "tool", "generated_at", "tokenizer", "stage"):
        _append_xlsx(ws, [key, metadata[key]])
    _append_xlsx(ws, ["empty cell", "not measured; 0 is a measured zero"])


def _write_xlsx(records, sources, categories, columns, summary_columns, out: Path,
                language_table, language_method, figma=None, metadata=None) -> None:
    from openpyxl import Workbook
    from openpyxl.utils import get_column_letter

    wb = Workbook(write_only=True)
    by_source = wb.create_sheet("sources")
    files = wb.create_sheet("files")
    by_category = wb.create_sheet("categories")
    for sheet, width in ((by_source, len(summary_columns) + 1), (files, len(columns)),
                         (by_category, len(summary_columns) + 1)):
        sheet.freeze_panes = "B2"
        for column in range(2, width + 1):
            sheet.column_dimensions[get_column_letter(column)].width = 22
    files.column_dimensions["A"].width = 70
    files.column_dimensions["E"].width = 50
    for column in ("note", "duplicate_of"):
        files.column_dimensions[get_column_letter(columns.index(column) + 1)].width = 70
    files.auto_filter.ref = f"A1:{get_column_letter(len(columns))}{len(records) + 1}"
    _summary_sheet(by_source, "source", *sources, summary_columns)
    _append_xlsx(files, columns, header=True)
    for r in records:
        _append_xlsx(files, [_short_path(r[c]) if c == "file" else r[c] for c in columns], columns=columns)
    language_columns = [c for c in columns if c == "language_letters" or c.endswith("_percent")]
    total = _files_total(sources[1], language_columns)
    _append_xlsx(files, [total.get(c) for c in columns], total=True, columns=columns)
    _summary_sheet(by_category, "category", *categories, summary_columns)
    if language_table is not None:
        ws = wb.create_sheet("languages")
        header = ["language", "name", "letters", "percent"]
        ws.freeze_panes = "B2"
        for column in "ABCD":
            ws.column_dimensions[column].width = 24
        _append_xlsx(ws, header, header=True)
        for record in language_table:
            _append_xlsx(ws, [record[c] for c in header], columns=header)
        letter_total = sum(r["letters"] for r in language_table)
        _append_xlsx(ws, ["TOTAL", "", letter_total, 100.0 if letter_total else 0.0], total=True, columns=header)
        _append_xlsx(ws, [])
        for key, value in language_method.items():
            if isinstance(value, dict):
                value = ", ".join(f"{code}: {name}" for code, name in sorted(value.items()))
            _append_xlsx(ws, [key, value])
    if figma is not None:
        from .figma import FIGMA_COLUMNS, FIGMA_HEADERS

        ws = wb.create_sheet("figma")
        ws.freeze_panes = "B2"
        widths = (50, 80, 55, 60, 90, 22)
        for index, width in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(index)].width = width
        ws.row_dimensions[1].height = 30
        _append_xlsx(ws, FIGMA_HEADERS, header=True, wrap=True)
        for index, record in enumerate(figma, 2):
            values = [record.get(c) if record.get(c) is not None else "неизвестно" for c in FIGMA_COLUMNS]
            lines = max(sum(max(1, ceil(len(line) / (width - 2))) for line in str(value).split("\n"))
                        for value, width in zip(values, widths))
            ws.row_dimensions[index].height = min(409, max(45, lines * 14 + 8))
            _append_xlsx(ws, values, wrap=True)
        ws.auto_filter.ref = f"A1:F{len(figma) + 1}"
    if metadata is not None:
        _metadata_sheets(wb, metadata)
    wb.save(out)


def _md_table(header: list[str], rows: list[list]) -> str:
    def cell(v):
        return "" if v is None else str(v).replace("|", "\\|").replace("\n", " ")

    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(cell(v) for v in r) + " |" for r in rows]
    return "\n".join(lines)


def _md_summary(by: str, summary: list[dict], total: dict, summary_columns) -> str:
    header = [by] + summary_columns
    return _md_table(header, [[s[c] for c in header] for s in summary + [total]])


def _markdown(records, sources, categories, columns, summary_columns,
              language_table, language_method, definitions, languages_only) -> str:
    total = sources[1]
    introduction = "# Languages\n\n" if languages_only else (
        f"# Tokens ({ENCODING_NAME})\n\n"
        f"**Full input with attachments: {_n(total['dirty_with_attachments'])}**; "
        f"clean with attachments: {_n(total['clean_with_attachments'])}; "
        f"unique clean with attachments: {_n(total['unique_clean_with_attachments'])}.\n\n"
        f"With attachments + speech ({_n(total['media_speech_tokens'])} tokens for "
        f"{total['media_seconds'] / 3600:,.1f} h of audio/video): full "
        f"{_n(total['dirty_with_attachments_speech'])}; clean {_n(total['clean_with_attachments_speech'])}.\n\n"
    )
    language_section = ""
    if language_table is not None:
        header = ["language", "name", "letters", "percent"]
        language_section = ("\n\n## Languages\n\n" + _md_table(header, [[r[c] for c in header] for r in language_table])
                            + "\n\n" + json.dumps(language_method, ensure_ascii=False))
    return (
        introduction +
        "## By source\n\n"
        + _md_summary("source", *sources, summary_columns)
        + "\n\n## By category\n\n"
        + _md_summary("category", *categories, summary_columns)
        + "\n\n## Files\n\n"
        + _md_table(columns, [[r[c] for c in columns] for r in records])
        + language_section
        + "\n\n## Column definitions\n\n"
        + "\n".join(f"- `{key}`: {value}" for key, value in definitions.items()) + "\n"
    )


def _n(value: int) -> str:
    return f"{value:,}"


def _clip(text: str, width: int) -> str:
    return text if len(text) <= width else "…" + text[-(width - 1):]


def _print_groups(title: str, by: str, summary: list[dict], total: dict, top: int) -> None:
    shown = summary[:top]
    width = min(40, max([len(s[by]) for s in shown] + [len(by), len("TOTAL")]))
    print(f"\n{title}:")
    print(f"{by:<{width}} {'files':>7} {'clean':>14} {'dirty':>14} {'attachments':>14} "
          f"{'clean+attach':>14} {'dirty+attach':>14} {'unique clean+att':>16} {'errors':>7} {'not counted':>12}")
    for s in shown + [total]:
        if s is total and len(summary) > top:
            print(f"… {len(summary) - top} more in the report")
        print(f"{_clip(s[by], width):<{width}} {s['files']:>7} {_n(s['clean_tokens']):>14} "
              f"{_n(s['dirty_tokens']):>14} {_n(s['attachment_tokens']):>14} "
              f"{_n(s['clean_with_attachments']):>14} {_n(s['dirty_with_attachments']):>14} "
              f"{_n(s['unique_clean_with_attachments']):>16} "
              f"{s['errors']:>7} {s['not_counted']:>12}")


def print_languages(rows: list[Row]) -> None:
    print("\nLanguages (percent of clean letters including unknown; text attachments and duplicates included):")
    summary = languages.totals(rows)
    for entry in summary:
        print(f"{entry['language']:<8} {entry['name']:<16} {entry['percent']:7.2f}%  {_n(entry['letters'])} letters")
    if not summary:
        print("No alphabetic clean text found; language shares are undefined (report columns contain zero).")
    print(f"Read errors: {sum(row.error for row in rows)}; "
          f"clean extraction errors: {sum(row.counted and not row.clean_counted for row in rows)}")


def print_summary(rows: list[Row], top: int = 25, *, with_languages: bool = False,
                  languages_only: bool = False) -> None:
    mark_duplicates(rows)
    if languages_only:
        print_languages(rows)
        return
    shown = sorted(rows, key=lambda r: -r.total_tokens)[:top]
    width = min(70, max([len(r.path) for r in shown] + [4]))
    title = "Files" if len(rows) <= top else f"Top {top} files by tokens (report rows: {len(rows)})"
    if shown:
        print(f"\n{title}:")
        print(f"{'file':<{width}}  {'category':<12} {'clean+attach':>14} {'dirty+attach':>14}  note")
    for r in shown:
        print(f"{_clip(r.path, width):<{width}}  {r.category:<12} {_n(r.clean_with_attachments):>14} "
              f"{_n(r.dirty_with_attachments):>14}  {r.note}")
    _print_groups("By source", "source", *summarize(rows, "source"), top)
    summary, total = summarize(rows, "category")
    _print_groups("By category", "category", summary, total, len(summary))
    print(f"\nTotal {ENCODING_NAME}: {_n(total['total_tokens'])} tokens "
          f"(text {_n(total['text_tokens'])}, images {_n(total['image_tokens'])})")
    print(f"Clean text: {_n(total['clean_tokens'])}; clean with attachments: {_n(total['clean_with_attachments'])}; "
          f"unique clean with attachments: {_n(total['unique_clean_with_attachments'])}")
    if total["media_seconds"] or total["media_no_duration"]:
        print(f"Audio/video: {total['media_files']} files, {total['media_seconds'] / 3600:,.1f} h, "
              f"speech {_n(total['media_speech_tokens'])} tokens (duration unknown: "
              f"{total['media_no_duration']}); with attachments + speech: clean "
              f"{_n(total['clean_with_attachments_speech'])}, dirty {_n(total['dirty_with_attachments_speech'])}")
    print(f"Exact duplicate files: {total['duplicate_files']} ({_n(total['duplicate_tokens'])} full tokens); "
          f"read errors: {total['errors']}; clean extraction errors: {total['clean_errors']}")
    if with_languages:
        print_languages(rows)
