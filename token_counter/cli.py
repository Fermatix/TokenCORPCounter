"""Command line: walk a folder, count tokens for every file in parallel, print and save the report."""

from __future__ import annotations

import argparse
import fnmatch
import logging
import os
import sys
import tempfile
import time
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, ThreadPoolExecutor, wait
from multiprocessing import get_context
from pathlib import Path

from . import languages, tokens
from .containers import is_junk
from .core import SPEECH_TOKENS_PER_MINUTE, Options, Row, Source
from .report import print_summary, write_report
from .scanner import scan


def _input_path(value: str) -> Path:
    if not value.strip():
        raise argparse.ArgumentTypeError("input path must not be empty")
    return Path(value)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="token_counter",
        description="Counts o200k_base tokens (GPT-4o / GPT-4.1 / o-series) for every file in a folder: "
        "text, JSON/JSONL, spreadsheets, documents, PDF, images, archives and e-mail. "
        "Audio and video get speech tokens from their duration in separate columns; other binaries are listed with zero tokens.",
    )
    p.add_argument("--path", required=True, type=_input_path, help="folder (walked recursively) or a single file")
    p.add_argument("--out", type=Path, help="report file: .xlsx, .csv, .json or .md; a folder uses the default report name")
    language_flags = p.add_mutually_exclusive_group()
    language_flags.add_argument("--no-languages", dest="languages", action="store_false", default=True,
                               help="skip local language identification (enabled by default)")
    language_flags.add_argument("--languages-only", action="store_true",
                               help="identify languages locally without loading a tokenizer or counting tokens")
    p.add_argument("--image-detail", choices=["high", "low"], default="high",
                   help="GPT-4o image token estimate: high uses resized dimensions, low=85 per image (default: high)")
    p.add_argument("--base64", action="store_true",
                   help="add a base64_tokens column for each reported file's locally encoded raw bytes; "
                   "not included in the clean or full totals")
    p.add_argument("--speech-tokens-per-minute", type=float, default=SPEECH_TOKENS_PER_MINUTE, metavar="N",
                   help="speech tokens per minute of audio/video duration read from the container header "
                   f"(default: {SPEECH_TOKENS_PER_MINUTE:g}, calibrated on call transcripts); "
                   "reported in separate media_* and *_speech columns")
    p.add_argument("--no-speech", dest="speech", action="store_false", default=True,
                   help="do not read audio/video durations or count speech tokens")
    p.add_argument("--exclude", action="append", default=[], metavar="GLOB",
                   help="skip files and folders matching a glob, repeatable: --exclude '*.log'")
    # Lingua already uses native threads. More file processes duplicate its models and can
    # contend for CPU; three were faster than two, four or twelve on the mixed benchmark.
    p.add_argument("--workers", type=int, default=min(3, os.cpu_count() or 1),
                   help="number of parallel file workers (default: up to 3 to limit model copies)")
    p.add_argument("--max-member-mb", type=int, default=2048,
                   help="do not extract archive members larger than N MB (zip bomb guard)")
    p.add_argument("--no-files", dest="files", action="store_false", default=True,
                   help="leave per-file rows out of the report (totals by source and category only)")
    p.add_argument("--figma", action="store_true", help="analyze Figma locally; install missing tools/model on first use")
    p.add_argument("--figma-model", type=Path, help="existing local vision-model directory (default: download to cache on first --figma)")
    p.add_argument("--figma-device", choices=["auto", "cpu", "cuda", "mps"], default="auto",
                   help="local Figma inference device (default: auto)")
    p.add_argument("--figma-max-screens", type=int, default=12,
                   help="maximum visually analyzed screens per Figma export (default: 12; coverage is reported)")
    p.add_argument("--no-metadata", dest="metadata", action="store_false", default=True,
                   help="leave out the metadata table (records, people, periods per source)")
    p.add_argument("--metadata-depth", type=int, default=1, metavar="N",
                   help="path levels that define a metadata source (default 1: same as the sources sheet; "
                   "2 splits each top-level folder or archive into its subfolders)")
    p.add_argument("--stage", choices=["original", "anonymized"],
                   help="processing stage of the input, written to the metadata table")
    p.add_argument("--top", type=int, default=25, help="how many of the heaviest files and sources to show in the console")
    args = p.parse_args(argv)
    if args.languages_only and args.base64:
        p.error("--base64 cannot be combined with --languages-only")
    if args.languages_only and args.figma:
        p.error("--figma cannot be combined with --languages-only")
    if not args.figma and (args.figma_model or args.figma_device != "auto" or args.figma_max_screens != 12):
        p.error("Figma options require --figma")
    if args.metadata_depth < 1:
        p.error("--metadata-depth must be positive")
    if not args.metadata and args.metadata_depth != 1:
        p.error("--metadata-depth requires the metadata table")
    if args.figma_max_screens < 1:
        p.error("--figma-max-screens must be positive")
    return args


def _excluded(rel: str, patterns: list[str]) -> bool:
    name = rel.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(name, pat) for pat in patterns)


def iter_files(root: Path, patterns: list[str], skip: set[Path]):
    if root.is_file():
        yield root, root.name
        return
    for dirpath, dirnames, filenames in os.walk(root):
        base = Path(dirpath)
        dirnames[:] = sorted(
            d for d in dirnames
            if d != "__MACOSX" and not _excluded((base / d).relative_to(root).as_posix(), patterns)
            and (base / d).resolve() not in skip
        )
        for name in sorted(filenames):
            file = base / name
            rel = file.relative_to(root).as_posix()
            if is_junk(name) or _excluded(rel, patterns) or file.resolve() in skip or not file.is_file():
                continue
            yield file, rel


def _size(file: Path) -> int:
    try:
        return file.stat().st_size
    except OSError:
        return 0


def _scan_file(file: Path, rel: str, opts: Options, metadata_depth: int = 1) -> list[Row]:
    try:
        src = Source.from_file(file, rel)
    except OSError as e:
        return [Row(rel, "error", file.suffix.lstrip(".").lower(), "error", 0, counted=False,
                    error=True, clean_counted=False,
                    notes=[f"unreadable: {e}"])]
    rows = scan(src, opts)
    if opts.metadata:
        _merge_file_facts(rows, metadata_depth)
    return rows


def _scan_files(pool, files: list[tuple[Path, str]], opts: Options, metadata_depth: int, workers: int):
    """Keep the task queue bounded while starting the largest files first."""
    order = iter(sorted(range(len(files)), key=lambda i: -_size(files[i][0])))
    pending = {}

    def refill() -> None:
        while len(pending) < workers * 2:
            i = next(order, None)
            if i is None:
                break
            pending[pool.submit(_scan_file, *files[i], opts, metadata_depth)] = i

    refill()
    while pending:
        completed, _ = wait(pending, return_when=FIRST_COMPLETED)
        while completed:
            future = completed.pop()
            i = pending.pop(future)
            rows = future.result()
            del future
            yield i, rows
            refill()


def _merge_file_facts(rows: list[Row], depth: int) -> None:
    """One merged facts object per source on its first row instead of one per e-mail or message.

    Facts and unique notes are kept in full, in the same order as merging row by row.
    """
    from .metadata.table import collect_facts, source_at

    holders: dict[str, Row] = {}
    for row in rows:
        if row.meta is not None:
            holders.setdefault(source_at(row.path, depth), row)
    for source, facts in collect_facts(rows, depth).items():
        holders[source].meta = facts


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    root: Path = args.path.expanduser()
    if not root.exists():
        print(f"Path not found: {root}", file=sys.stderr)
        return 2
    out: Path | None = args.out.expanduser() if args.out else None
    if out is not None and (out.is_dir() or not out.suffix):
        out = out / ("language_report.xlsx" if args.languages_only else "token_report.xlsx")

    # Parser warnings about damaged files would garble the output; failures end up in the "note" column.
    for noisy in ("pypdf", "extract_msg", "olefile", "py7zr"):
        logging.getLogger(noisy).setLevel(logging.CRITICAL)

    try:
        if not args.languages_only:
            tokens.encoding()
    except Exception as e:
        print(f"Failed to load the local {tokens.ENCODING_NAME} vocabulary: {e}", file=sys.stderr)
        return 1
    try:
        if args.languages:
            languages.detector()
    except Exception as e:
        print(f"Failed to load local language models: {e}. Run make setup to install dependencies.", file=sys.stderr)
        return 1

    if args.figma:
        from .figma_setup import FigmaSetupError, prepare_figma

        try:
            args.figma_model = prepare_figma(args.figma_model)
        except FigmaSetupError as error:
            print(f"Figma: {error} Продолжаю подсчёт; недоступный визуальный анализ будет отмечен в отчёте.",
                  file=sys.stderr, flush=True)
        with tempfile.TemporaryDirectory(prefix="token_counter_figma_") as staging:
            return _run(args, root, out, staging)
    return _run(args, root, out)


def _run(args: argparse.Namespace, root: Path, out: Path | None, staging: str = "") -> int:
    opts = Options(image_detail=args.image_detail, base64=args.base64,
                   max_member_bytes=args.max_member_mb << 20,
                   languages=args.languages, languages_only=args.languages_only,
                   figma=args.figma, figma_staging=staging,
                   speech=args.speech, speech_tokens_per_minute=args.speech_tokens_per_minute,
                   metadata=args.metadata)
    skip = {out.resolve()} if out else set()
    if args.figma:
        from .figma_model import cache_root, default_model_path

        skip.update({cache_root().resolve(), (args.figma_model or default_model_path()).expanduser().resolve()})
        if out and out.suffix.lower() not in {".json", ".md", ".xlsx"}:
            skip.add(out.with_name(out.stem + ".figma.csv").resolve())
    if args.metadata and out and out.suffix.lower() not in {".json", ".md", ".xlsx"}:
        skip.add(out.with_name(out.stem + ".metadata.csv").resolve())
    if args.metadata and out and out.suffix.lower() == ".xlsx":
        skip.add(out.with_name(out.stem + ".metadata.json").resolve())
    files = list(iter_files(root, args.exclude, skip))
    if not files:
        print("No files found.", file=sys.stderr)
        return 1

    started = time.monotonic()
    results: list[list[Row]] = [[] for _ in files]
    facts: dict = {}  # metadata merged per source as files finish, so only one copy stays in memory
    show_progress = sys.stderr.isatty()
    workers = min(max(1, args.workers), len(files))
    use_processes = workers > 1 and opts.languages
    executor = ProcessPoolExecutor if use_processes else ThreadPoolExecutor
    executor_options = {"mp_context": get_context("spawn")} if use_processes else {}
    finished = [False] * len(files)
    merged = 0  # metadata is merged in file order, so the result does not depend on timing
    with executor(max_workers=workers, **executor_options) as pool:
        for done, (i, file_rows) in enumerate(_scan_files(pool, files, opts, args.metadata_depth, workers), 1):
            results[i] = file_rows
            finished[i] = True
            if args.metadata:
                from .metadata.table import collect_facts

                while merged < len(files) and finished[merged]:
                    collect_facts(results[merged], args.metadata_depth, facts)
                    merged += 1
            if show_progress:
                print(f"\r\033[K[{done}/{len(files)}] {files[i][1][-80:]}", end="", file=sys.stderr, flush=True)
    if show_progress:
        print("\r\033[K", end="", file=sys.stderr)

    rows = [row for file_rows in results for row in file_rows]
    figma_reports = None
    if args.figma:
        from .figma import analyze_staged

        print("Figma: analyzing collected local exports…", file=sys.stderr, flush=True)
        figma_reports = analyze_staged(Path(staging), model_path=args.figma_model, device=args.figma_device,
                                       max_screens=args.figma_max_screens)
        if not figma_reports:
            print("Figma: no supported exports found (expected .fig or Figma scene JSON).")
        for report in figma_reports:
            people = report["people_count"] if report["people_count"] is not None else "неизвестно"
            print(f"\nFigma: {report['file']} [{report['status']}]\n{report['product']}\n"
                  f"{report['volume']}\n{report['complexity']}\nКоличество людей: {people}\n"
                  f"{report['visual_assessment']}")
    print_summary(rows, top=args.top, with_languages=args.languages, languages_only=args.languages_only)
    metadata = None
    if args.metadata:
        from .metadata.table import build_rows, payload

        table = build_rows(rows, stage=args.stage, languages_only=args.languages_only, depth=args.metadata_depth,
                           facts=facts)
        metadata = payload(table, stage=args.stage, languages_only=args.languages_only)
        recognized = sum(1 for record in table if record["platforms"])
        print(f"Metadata: {len(table)} sources, {recognized} with recognized records")
        from .metadata.schema import print_views

        print_views(table, metadata["columns"], top=args.top)
        failed = [row for row in rows if row.meta_error]
        if failed:
            print(f"Metadata not parsed in {len(failed)} files (their records are missing from the table), "
                  f"for example: {failed[0].path[-80:]}: {failed[0].meta_error}")
    print(f"Files: {len(files)}, report rows: {len(rows)}, time: {time.monotonic() - started:.1f} s")
    if out is not None:
        write_report(rows, out, with_base64=args.base64, with_languages=args.languages,
                     languages_only=args.languages_only, with_files=args.files, figma=figma_reports,
                     metadata=metadata)
        print(f"Report: {out}")
    return 0
