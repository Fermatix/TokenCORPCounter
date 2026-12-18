## Quick start

```bash
make setup
make count path="/path/to/files"
make languages path="/path/to/files"
```

Run `make setup` once with internet access: it creates `.venv`, installs the dependencies (Python 3.10+), and caches the tokenizer vocabulary in `~/.cache/tiktoken` (or `TIKTOKEN_CACHE_DIR` if set; not the temp folder, which the OS purges). Language models ship inside the Lingua package. File analysis then runs locally without network access. Normal counting never installs packages or downloads models/vocabularies; a missing tokenizer cache produces an error asking you to run `make setup`. Optional `--figma` prepares its missing tools and model automatically before local inference, as described below.

## Figma analysis (optional)

The normal command keeps its existing behavior. Enable the separate hybrid mode with `--figma`:

```bash
make setup
make count path="/path/to/files" args="--figma"
# Equivalent shortcut:
make figma path="/path/to/files"
```

On the first `--figma` run, missing dependencies from `requirements-figma.txt` (including PyTorch and Torchvision) are installed in the running Python environment, the public Qwen3-VL-4B-Instruct weights (about **8.3 GiB**) are downloaded to the user's cache, and the native renderer is prepared if Node.js/npm is available. These preparation steps require internet access; no documents, images or scene contents are sent to a service. Subsequent runs reuse the installed tools and complete local model without contacting package or model servers. Shard presence and lengths are checked so an interrupted download is retried rather than mistaken for a ready model. `make setup-figma` remains available to prepare everything ahead of time, for example before working offline. Torchvision is required by the model's processor even for still images. The model requires several GB of disk and memory. For Figma vision, Python 3.12 is recommended. Native `.fig` support requires Node.js **22+**; install it and run `make setup-figma-native` if it was absent during setup. These optional dependencies are not needed for normal counting.

### macOS and Windows

The inference backend is PyTorch/Transformers on both systems: CPU, CUDA on supported hardware, or MPS on supported Macs. `auto` selects CUDA, then MPS, then CPU. Choose explicitly with `args="--figma --figma-device cpu"`. Accelerator support depends on the installed PyTorch build. The Windows Makefile selects `.venv/Scripts/python.exe`; GNU Make is optional, because the same commands can be run in PowerShell:

```powershell
python tools/setup.py base
.\.venv\Scripts\python.exe -m token_counter --path "C:\Data" --out "C:\Reports\tokens.xlsx" --figma
```

To download the reference model to a different directory ahead of time, use `python tools/setup.py figma --model-dir PATH`, then pass `--figma-model PATH` during analysis. An existing compatible local Transformers vision model can also be supplied this way; remote model IDs are not accepted. An explicit `--figma-model` path or `TOKEN_COUNTER_FIGMA_MODEL` override must already contain a complete model; automatic preparation never writes reference weights over a custom choice. Without an override, missing reference weights are downloaded automatically. The 50-sample integration run uses a real local model on macOS/MPS; an actual Windows run has not yet been performed.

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
| `--image-detail high\|low` | GPT-4o image estimate: dimensions and tiles with `high` (default), 85 tokens per image with `low` |
| `--base64` | add a `base64_tokens` column for the encoded bytes of each reported file; not included in the clean or full totals |
| `--no-languages` | disable language identification, which is enabled by default |
| `--languages-only` | identify languages without counting tokens or loading the tokenizer vocabulary; incompatible with `--base64` |
| `--speech-tokens-per-minute N` | speech tokens per minute of audio/video, 180 by default (see Audio and video) |
| `--no-speech` | do not read audio/video durations; media rows stay at zero as before |
| `--exclude GLOB` | skip files and folders matching a glob, repeatable |
| `--workers N` | number of processes when identifying languages (threads with `--no-languages`), up to 8 by default |
| `--max-member-mb N` | do not extract archive members larger than N MB, 2048 by default |
| `--no-metadata` | leave out the metadata table; the rest of the report is unchanged |
| `--metadata-depth N` | path levels that define a metadata source; 1 (default) matches the `sources` sheet, 2 splits each top-level folder or archive into its subfolders |
| `--stage original\|anonymized` | processing stage of the input, written to the metadata table |
| `--top N` | how many of the heaviest files and sources to show in the console |

## Report

The `.xlsx` report has four sheets (three with `--no-languages`), plus the two metadata sheets described in [Metadata table](#metadata-table):

1. `sources` — totals per source. A source is each folder or file directly inside `--path`; an archive in the root counts as one source with everything inside it.
2. `files` — every file, including archive members and e-mail attachments. Ordinary file paths show the last directory and filename (`dir/file.txt`). Archive members retain the archive name and complete internal hierarchy (`archive.zip!/project/docs/file.txt`, including nested archives).
3. `categories` — totals per file type: text, pdf, image, media and so on.
4. `languages` — total letters and percentages for each detected language, plus the method, thresholds, model version and supported languages.

`.json` and `.md` contain the same tables; `.csv` holds a single table, so it gets the files. Language columns also appear in the files, sources and categories tables and their totals. `--languages-only` leaves token columns out of all report formats.

### Archive contents

ZIP, TAR, GZIP/BZIP2/XZ, 7z and RAR are traversed recursively. Each member has its own file row, type, token counts and status. Directory names are retained in member paths; directory entries themselves are not token-bearing files. `sources` keeps a separate total for the enclosing source, so file rows are not counted twice. Omit `--no-files` to retain the detailed listing (the default).

An unreadable, encrypted or oversized member gets an explicit uncounted/error row without discarding readable siblings. System metadata files inside archives remain visible as skipped rows. RAR uses `rarfile`; compressed entries additionally require a compatible local backend such as `unrar`, `unar`, `7z` or `bsdtar`. If none is installed, available RAR headers are still listed individually with the extraction failure. The counter does not download tools or guess tokens for unreadable files.

A previously aggregated catalog CSV contains no original file contents. To obtain the full listing, run the counter on the original archive or extracted directory, for example `make count path="/data/basecamp.zip" out="basecamp-files.xlsx"`.

| Column | Meaning |
|---|---|
| `clean_tokens` | main content without export service fields or markup; excludes attachments and byte-identical copies |
| `dirty_tokens` | full main text, including service fields and markup; excludes attachments |
| `clean_attachment_text_tokens` | clean text extracted from attachment files, without byte-identical copies |
| `attachment_text_tokens` | full text extracted from attachment files |
| `image_tokens` | estimated vision tokens of standalone and embedded images |
| `attachment_tokens` | `attachment_text_tokens + image_tokens` |
| `clean_with_attachments` | `clean_tokens + clean_attachment_text_tokens + image_tokens` without byte-identical copies within each source, content type and main/attachment role; `dirty_*` keep the copies |
| `dirty_with_attachments` | `dirty_tokens + attachment_tokens`, including duplicates |
| `unique_clean_with_attachments` | same as `clean_with_attachments`, kept for compatibility |
| `duplicate_tokens` | full tokens of those copies, already included in the full total; do not add again |
| `media_seconds` | audio/video duration read from the container header |
| `media_speech_tokens` | `media_seconds / 60 × --speech-tokens-per-minute` |
| `clean_with_attachments_speech`, `dirty_with_attachments_speech`, `unique_clean_with_attachments_speech` | the matching `*_with_attachments` total plus `media_speech_tokens`; clean totals skip byte-identical copies |
| `media_files`, `media_no_duration` | audio/video files, and those whose duration could not be read (summary sheets) |
| `duplicate_of` | path of the first identical file; available on the `files` sheet |
| `errors` | files whose contents could not be read |
| `clean_errors` | files with a full count but a failed clean-content extraction |
| `not_counted` | all unsupported, skipped or unreadable files, including `errors` |
| `language_letters` | alphabetic characters analyzed in clean prose, including text attachments and unknown segments; code, identifiers, placeholders and links excluded |
| `en_percent`, `ru_percent`, etc. | percentage of `language_letters` assigned to that ISO 639-1 language; columns are added for languages actually found |
| `unknown_percent` | share of short or ambiguous text; stays in the denominator |

## Metadata table

Every report also gets a metadata table, schema `corp-metadata-report/1`: one row per source (the same sources as the `sources` sheet). When one folder or archive holds several exports in subfolders, `--metadata-depth 2` makes each subfolder a source, also inside archives; files above that level stay with the folder or archive that contains them. Do not use it for a single export: its own subfolders would become separate rows. It describes what an export contains, so that it can be loaded into a catalog or CRM without opening the files again. `--no-metadata` turns it off.

- `.xlsx`: one readable sheet per data type with only the metrics that apply to it, then sheet `metadata` (the full table, one column per metric) and sheet `metadata_columns` (definitions, units, schema, tokenizer, stage and run time). The console prints the same per-type summary.
- `.json`: a `metadata` section with `schema`, `tool`, `generated_at`, `tokenizer`, `stage`, `columns` and `rows`.
- `.csv`: the table is written beside the report as `<name>.metadata.csv`. `.md`: a `Metadata` section.

Each source gets a data type. When its records are recognized, the platform decides (`detected_by` = `records`): Messenger, Task tracker, Wiki, Design, Email, CRM or Support. Otherwise the kinds of files decide (`detected_by` = `file types`): Calls & meetings when at least half are audio/video or the source is named like calls, meetings or transcripts (`source name`), Documents when at least half are Word, PDF, presentation, spreadsheet or Markdown files, else Files. The readable sheets select sources by data type (or by a nonzero value of their own metrics) and show:

| Sheet | Data types | Columns |
|---|---|---|
| `Datasets` | every source | `data_type`, `detected_by`, `platforms`, `export_status`, `clean_tokens_with_attachments`, `raw_tokens_with_attachments`, `clean_base_tokens`, `raw_base_tokens`, `total_bytes`, `base_files`, `attachment_files`, `base_bytes`, `attachment_bytes`, `start_date`, `end_date`, `languages`, `read_errors`, `metadata_errors` |
| `Messengers` | Messenger | `platforms`, `chats`, `messages`, `threads`, `replies`, `message_participants`, `message_attachments`, `start_date`, `end_date` |
| `Task trackers` | Task tracker | `platforms`, `projects`, `tasks`, `task_comments`, `task_assignees`, `task_participants`, `task_attachments`, `start_date`, `end_date` |
| `Documents & Wikis` | Design, Documents, Wiki | `platforms`, `documents`, `document_files`, `doc_comments`, `doc_participants`, `doc_attachments`, `start_date`, `end_date` |
| `Email` | Email | `emails`, `email_attachments`, `start_date`, `end_date` |
| `CRM & Support` | CRM, Support | `platforms`, `conversations`, `crm_leads`, `crm_contacts`, `crm_activities`, `start_date`, `end_date` |
| `Calls & meetings` | Calls & meetings | `detected_by`, `base_files`, `attachment_files`, `media_files`, `media_seconds`, `media_speech_tokens`, `clean_tokens_with_attachments`, `raw_tokens_with_attachments`, `total_bytes` |

An empty cell means "not measured"; `0` is a measured zero. Record counts come from export formats that are recognized by their structure:

| Kind | Formats |
|---|---|
| Messengers | Slack (daily channel files, per-channel JSONL), Telegram (`result.json` and Telegram Desktop HTML `messages*.html`), Discord (API, DiscordChatExporter, per-channel JSONL), Mattermost (DataExporter, bulk JSONL), LinkedIn (`messages.csv` of the data export) |
| Task trackers | Jira (DataExporter, JSON, XML backup), YouTrack (DataExporter, JSON), Trello (DataExporter, board JSON), Redmine JSON |
| Documents and wikis | Confluence (DataExporter, XML backup, JSON), Notion (Markdown export: pages only), Figma (DataExporter, comments JSON) |
| E-mail | `.eml`, `.msg`, `.mbox` (one row per message), mailbox JSON |
| CRM and support | Close, Intercom |

Rules:

- Records are counted once by their ID, also when an exporter writes the same record into several files (for example all issues and the same issues per project). Records without an ID are counted as they appear.
- Participants, assignees and authors are distinct IDs of one platform. They are left empty when a source mixes platforms: one person has a different ID in each system. IDs are hashed in memory and never written to the report.
- The period (`start_date`, `end_date`) uses creation times of recognized records: messages, issues, comments, pages, e-mails. Times with a zone are converted to UTC; times without one are taken as written. Files without records give no period.
- `export_status` and `export_notes` come from the exporter's own `report.json` (DataExporter). `partial` means an exporter reported gaps; `complete` that every recognized export in the source reported none; empty means no exporter report, or one that does not state completeness (a quick export). Notes are short labels, without IDs, file names or URLs.
- Main content and attachments: in addition to the token sheets' rule (attachment folders, e-mail attachments, standalone images, media and binaries), the metadata table treats exporter attachment paths as attachments when that exporter was recognized in the source, such as Mattermost `files/<id>/<name>`, YouTrack `issues/<id>/files/` and Figma renders. The token sheets keep their own rule; `clean_tokens_with_attachments` and `raw_tokens_with_attachments` equal the `sources` sheet.
- `metadata_errors` counts files of a recognized format that could not be parsed; their records are missing from the counts. The console names the first such file.

| Column | Unit | Meaning |
|---|---|---|
| `source` | text | A folder or file directly inside --path; an archive in the root is one source. With --metadata-depth N, folders and archives N levels deep. |
| `platforms` | text | Recognized export formats, comma separated. Empty: only files, no recognized records. |
| `data_type` | text | Messenger, Task tracker, Wiki, Design, Email, CRM, Support from the recognized platforms; without recognized records, from file types: Documents, Calls & meetings or Files. |
| `detected_by` | text | records: export format recognized from its records; file types: from the kinds of files; source name: a folder named like calls, meetings or transcripts without recognized records. |
| `stage` | text | --stage given at run time: original or anonymized. Empty when not given. |
| `export_status` | text | partial: an exporter reported gaps; complete: every recognized export reported none; empty: no exporter report, or a report that does not state completeness (for example a quick export). |
| `export_mode` | text | Exporter mode such as quick or full, when reported. |
| `export_notes` | text | Gaps reported by the exporter, shortened. |
| `clean_tokens_with_attachments` | tokens | Same as clean_with_attachments on the sources sheet. |
| `raw_tokens_with_attachments` | tokens | Same as dirty_with_attachments on the sources sheet. |
| `clean_base_tokens` | tokens | Clean text tokens of main-content files, attachments by the metadata rule and byte-identical copies within the source excluded. |
| `raw_base_tokens` | tokens | Full text tokens of main-content files, attachments by the metadata rule excluded. |
| `base_characters` | chars | Characters of the full extracted text of main-content files. |
| `tokenizer` | text | Tokenizer of all token columns. |
| `total_bytes` | bytes | Bytes of all file rows; GiB = bytes / 2^30. |
| `base_files` | count | File rows classified as main content. |
| `attachment_files` | count | File rows classified as attachments: attachment folders and exporter attachment paths, e-mail attachments, standalone images, media and opaque binaries. |
| `base_bytes` | bytes | Bytes of main-content files. |
| `attachment_bytes` | bytes | Bytes of attachment files. |
| `read_errors` | count | Files whose contents could not be read. |
| `metadata_errors` | count | Files of a recognized format whose records could not be parsed; their records are missing. |
| `languages` | text | Language shares of clean letters, at least 1%, for example 'RU 61%, EN 38%'. |
| `start_date` | date | Earliest creation date of recognized records (messages, issues, comments, pages, e-mails); UTC when the time zone is known, otherwise as written. |
| `end_date` | date | Latest creation date of recognized records. |
| `dated_records` | count | Recognized records with a valid creation date; a record repeated in several files counts each time. |
| `undated_records` | count | Recognized records without a valid creation date. |
| `chats` | count | Distinct channels or chats with at least one recognized message. |
| `messages` | count | Distinct messages, replies included. |
| `threads` | count | Distinct messages that received a reply: thread roots in Slack and Mattermost, replied-to messages in Telegram and Discord (a reply chain is not followed to its root). |
| `replies` | count | Messages that answer a thread root or another message. |
| `message_participants` | count | Distinct message author IDs; empty when more than one chat platform is present. |
| `message_attachments` | count | File references in messages, not the number of downloaded files. |
| `projects` | count | Distinct projects or boards with at least one task. |
| `tasks` | count | Distinct issues or cards. |
| `task_comments` | count | Distinct comments on issues or cards. |
| `task_assignees` | count | Distinct assignee IDs; empty when more than one tracker is present. |
| `task_participants` | count | Distinct reporter, assignee and comment author IDs; empty when more than one tracker is present. |
| `task_attachments` | count | Attachment records of issues or cards. |
| `documents` | count | Distinct wiki pages, blog posts and design files; plain document files are not records. |
| `document_files` | count | Files of document types: Word, PDF, presentations, spreadsheets, Markdown; measured for every source. |
| `doc_comments` | count | Distinct comments on pages or design files. |
| `doc_participants` | count | Distinct page, comment and version author IDs; empty when more than one platform is present. |
| `doc_attachments` | count | Attachment records of pages. |
| `emails` | count | Distinct e-mail messages (by Message-ID when present). |
| `email_attachments` | count | Non-inline attachments of e-mail messages. |
| `conversations` | count | Distinct support conversations or tickets. |
| `crm_leads` | count | Distinct CRM leads. |
| `crm_contacts` | count | Distinct CRM contacts. |
| `crm_activities` | count | Distinct CRM activities linked to leads. |
| `media_files` | count | Audio and video file rows, not calls. |
| `media_seconds` | seconds | Duration of audio and video from container headers, estimated from size when missing. |
| `media_speech_tokens` | tokens | Estimated speech tokens of audio and video (media_speech_tokens of the sources sheet); not included in the other token columns. |

## Language percentages

Lingua's bundled models support 75 languages. Shares are weighted by alphabetic characters, including `unknown`, rather than averaging file percentages. Duplicate files remain included. These are estimated language shares, not confidence scores.

Source code and diffs are excluded from language identification in their entirety, including comments and string literals. Their tokens still count. Markdown code blocks and inline code, technical identifiers, hashes, paths, placeholders, Slack mention/emoji markup, URLs and email addresses are also excluded from language shares. Figma JSON under a `Figma` directory contributes only `characters` fields to clean text; geometry, styles and layer names stay in the dirty count. Exported `text_layers.txt` prefixes such as `[Page / Layer]` are excluded from language analysis.

Sentences and lines are processed in fragments of up to 1,000 characters, splitting mixed scripts and keeping Japanese kana and kanji together. Adjacent short labels in the same script share bounded context (about 400 characters). A fragment needs at least 20 letters, a top Lingua score of 0.5 and a lead of 0.2 over the next language; otherwise its letters remain `unknown`. Lingua scores are not calibrated probabilities. Short phrases and mixed languages using the same script can remain ambiguous.

## Images

`image_tokens` uses the [documented GPT-4o sizing rules](https://developers.openai.com/api/docs/guides/images-vision#calculating-costs). With `high`, fit the image within 2048 × 2048 pixels, then reduce its short side to 768 if necessary, rounding the other dimension down. Smaller images are not enlarged. The estimate is `85 + 170 × ceil(width / 512) × ceil(height / 512)` after resizing. With `low`, it is 85 tokens per image.

The dimensions and detail determine the estimate: a screenshot, diagram and photograph of the same size have the same token count. File size and compression do not change it. This estimate is specific to GPT-4o, not a universal formula for every vision model. For example, 512 × 512 in high detail is 255 tokens; 1024 × 1024 is 765.

Standalone and embedded images contribute to the existing `image_tokens` column and attachment totals once. No OCR is performed. Animated and multipage image files contribute only their first frame. For PDF documents, the counter uses embedded image objects, counting each object once, rather than rendering pages as vision inputs. Remote images are never fetched.

## Audio and video

Audio and video files (standalone, archive members, e-mail attachments) get their duration from the container header without decoding: MP4/MOV/M4A/3GP (including `moov` at the end of the file), MP3, Ogg/Opus, FLAC, WAV, AIFF, WMV/ASF via `mutagen`; Matroska/WebM and AVI by a built-in header reader; anything else via `ffprobe` when it is installed and the file is on disk. Members larger than 256 MB are spilled to a temporary file first, so `ffprobe` also applies to them. A file whose duration cannot be read gets zero and a `duration unknown` note; its size is never used instead.

`media_speech_tokens` is duration × the per-minute rate. The default of 180 is the median `o200k_base` count of transcript speech text per minute of recording over 20 Fermatix call recordings (interquartile range 164–207; with timestamps and speaker labels the transcripts give 244 per minute). The existing columns, including `not_counted`, keep their old meaning, so earlier reports remain comparable; use the `*_speech` totals for text + attachments + speech.

## Base64

`--base64` encodes the raw bytes of each reported file locally and counts the resulting string with `o200k_base`. Archive members have their own rows; the outer archive is not encoded again. The result stays in the optional `base64_tokens` column and is not added to text or image totals. It measures the encoded string, not vision tokens.

Base64 strings already inside JSON are not automatically decoded into image attachments. Raw JSON strings contribute to the dirty text count; `base64` / `data_base64` service fields and `data:` values are excluded from clean text. No file data is sent anywhere.
