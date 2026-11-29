## Quick start

```bash
make setup
make count path="/path/to/files"
make languages path="/path/to/files"
```

Run `make setup` once with internet access: it creates `.venv`, installs the dependencies (Python 3.10+), and caches the tokenizer vocabulary. Language models ship inside the Lingua package. File analysis then runs locally without network access. The analysis commands never install packages or download models/vocabularies; a missing tokenizer cache produces an error asking you to run `make setup`.

`make count` writes `token_report.xlsx` with tokens and language percentages. `make languages` writes `language_report.xlsx` and skips token counting completely; it does not need the tokenizer vocabulary. Override the output with `out=` and pass extra flags with `args=`:

```bash
make count path="/path/to/files" out="/path/to/report.csv" args="--base64 --exclude '*.log'"
make languages path="/path/to/files" out="/path/to/languages.json" args="--exclude '*.log'"
make count path="/path/to/files" args="--no-languages"
make test
```

## Running directly

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -c 'from token_counter.tokens import prepare_encoding; prepare_encoding()'
.venv/bin/python token_counter --path "/path/to/files" --out "/path/to/report.xlsx"
.venv/bin/python -m token_counter --path "/path/to/files" --languages-only --out "/path/to/languages.xlsx"
```

Quote paths that contain spaces or non-ASCII characters. The report format is taken from the `--out` extension.

| Flag | What it does |
|---|---|
| `--path` | folder (walked recursively) or a single file |
| `--out` | report: `.xlsx`, `.csv`, `.json`, `.md`; a folder means `token_report.xlsx` inside it (`language_report.xlsx` with `--languages-only`); without the flag — console only |
| `--image-detail high\|low` | image token mode, `high` by default |
| `--base64` | add a `base64_tokens` column: each whole file as base64, as in a raw API request; not included in the clean or full totals |
| `--no-languages` | disable language identification, which is enabled by default |
| `--languages-only` | identify languages without counting tokens or loading the tokenizer vocabulary; incompatible with `--base64` |
| `--exclude GLOB` | skip files and folders matching a glob, repeatable |
| `--workers N` | number of processes when identifying languages (threads with `--no-languages`), up to 8 by default |
| `--max-member-mb N` | do not extract archive members larger than N MB, 2048 by default |
| `--top N` | how many of the heaviest files and sources to show in the console |

## Report

The `.xlsx` report has four sheets (three with `--no-languages`):

1. `sources` — totals per source. A source is each folder or file directly inside `--path`; an archive in the root counts as one source with everything inside it.
2. `files` — every file, including archive members (`archive.zip!/dir/file.txt`) and e-mail attachments.
3. `categories` — totals per file type: text, pdf, image, media and so on.
4. `languages` — total letters and percentages for each detected language, plus the method, thresholds, model version and supported languages.

`.json` and `.md` contain the same tables; `.csv` holds a single table, so it gets the files. Language columns also appear in the files, sources and categories tables and their totals. `--languages-only` leaves token columns out of all report formats.

| Column | Meaning |
|---|---|
| `clean_tokens` | main content without export service fields or markup; excludes attachments |
| `dirty_tokens` | full main text, including service fields and markup; excludes attachments |
| `clean_attachment_text_tokens` | clean text extracted from attachment files |
| `attachment_text_tokens` | full text extracted from attachment files |
| `image_tokens` | estimated vision tokens of standalone and embedded images |
| `attachment_tokens` | `attachment_text_tokens + image_tokens` |
| `clean_with_attachments` | `clean_tokens + clean_attachment_text_tokens + image_tokens` |
| `dirty_with_attachments` | `dirty_tokens + attachment_tokens`, including duplicates |
| `unique_clean_with_attachments` | clean total after excluding byte-identical copies within each source, content type and main/attachment role |
| `duplicate_tokens` | full tokens of those copies, already included in the full total; do not add again |
| `duplicate_of` | path of the first identical file; available on the `files` sheet |
| `errors` | files whose contents could not be read |
| `clean_errors` | files with a full count but a failed clean-content extraction |
| `not_counted` | all unsupported, skipped or unreadable files, including `errors` |
| `language_letters` | alphabetic characters analyzed in clean text, including text attachments and unknown segments, excluding URLs and email addresses |
| `en_percent`, `ru_percent`, etc. | percentage of `language_letters` assigned to that ISO 639-1 language; columns are added for languages actually found |
| `unknown_percent` | share of short or ambiguous text; stays in the denominator |