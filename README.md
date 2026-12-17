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
| `--top N` | how many of the heaviest files and sources to show in the console |

## Report

The `.xlsx` report has four sheets (three with `--no-languages`):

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
