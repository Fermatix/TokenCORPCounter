import contextlib
import csv
import io
import json
import os
import socket
import tempfile
import unittest
import zipfile
from collections import OrderedDict
from email.message import EmailMessage
from pathlib import Path
from unittest import mock

from openpyxl import Workbook, load_workbook

from token_counter import languages, tokens
from token_counter.cli import main
from token_counter.core import Options, Source
from token_counter.report import summarize, write_report
from token_counter.scanner import scan

ENGLISH = "This is a sufficiently long English sentence about preparing documents for a project."
RUSSIAN = "Это достаточно длинный русский текст для проверки определения языка документа."


def scan_text(name, text, **options):
    data = text.encode() if isinstance(text, str) else text
    return scan(Source(name, Path(name).name, len(data), data=data), Options(languages=True, **options))


class LanguageDetectionTest(unittest.TestCase):
    def test_major_languages_in_different_scripts(self):
        samples = {
            "en": ENGLISH,
            "ru": RUSSIAN,
            "fr": "Bonjour, cette phrase est écrite en français pour vérifier la langue du document.",
            "de": "Dies ist ein längerer deutscher Text zur zuverlässigen Erkennung der Sprache eines Dokuments.",
            "es": "Este es un texto suficientemente largo en español para comprobar la identificación del idioma.",
            "pt": "Este é um texto suficientemente longo em português para verificar a identificação do idioma.",
            "uk": "Це достатньо довгий український текст для перевірки визначення мови документа.",
            "zh": "你好，世界！这是一段中文文字，用来测试语言识别功能，并检查程序的结果是否正确。",
            "ja": "これは言語検出機能をテストするために書かれた日本語の文章です。",
            "ko": "이 문장은 문서의 언어를 정확하게 확인하기 위해 한국어로 작성되었습니다.",
            "ar": "هذا نص طويل باللغة العربية لاختبار التعرف على لغة المستند بطريقة صحيحة وواضحة.",
            "hi": "यह दस्तावेज़ की भाषा की पहचान करने के लिए हिंदी में लिखा गया एक लंबा वाक्य है।",
        }
        self.assertEqual(len(languages.language_names()), 75)
        for code, text in samples.items():
            with self.subTest(language=code):
                [row] = scan_text("text.txt", text)
                self.assertEqual(row.language_counts, {code: sum(ch.isalpha() for ch in text)})

    def test_mixed_sentence_and_arbitrary_stream_boundaries(self):
        text = RUSSIAN.rstrip(".") + " " + ENGLISH
        expected = {"ru": 68, "en": 72}
        for size in (1, 7, 31, 10000):
            with self.subTest(chunk_size=size):
                counter = languages.LanguageCounter()
                for start in range(0, len(text), size):
                    counter.feed(text[start:start + size])
                self.assertEqual(counter.close(), expected)
                self.assertEqual(counter.close(), expected)

    def test_short_text_unknown_and_nonletters_do_not_distort_denominator(self):
        [row] = scan_text("text.txt", RUSSIAN + "\nok\nprologue\n12345 !!!\nhttps://example.test/path\nname@example.test")
        self.assertEqual(row.language_counts, {"ru": 68, "unknown": 10})
        _, total = summarize([row], "source")
        self.assertEqual(total["language_letters"], 78)
        self.assertAlmostEqual(total["unknown_percent"], 1000 / 78, places=5)

    def test_long_text_is_bounded_and_conserves_letters(self):
        text = (ENGLISH.rstrip(".") + " ") * 50
        counter = languages.LanguageCounter()
        counter.feed(text)
        self.assertLessEqual(len(counter._pending), languages.MAX_FRAGMENT_CHARS)
        self.assertEqual(sum(counter.close().values()), 72 * 50)

    def test_code_and_diffs_do_not_become_natural_language_percentages(self):
        text = 'import { ContentId } from "./contentIds";\nexport const CONTENT_MAP = {getText: getContentText};\n'
        for name in ("code.ts", "code.py", "history.patch", "Makefile"):
            with self.subTest(file=name):
                [row] = scan_text(name, text)
                self.assertEqual(row.language_counts, {})
                self.assertEqual(row.language_excluded_letters, languages.letters(text))
                self.assertEqual(row.text_tokens, tokens.count_text(text))
                self.assertEqual(row.clean_text_tokens, row.text_tokens)

    def test_short_ui_labels_share_context_without_fabricated_foreign_languages(self):
        text = "Choose Image Gallery\nOk\nCancel\nCreate Image gallery\nGo to the Library\nText / Text\n"
        expected = {"en": languages.letters(text)}
        for size in (1, 7, 10000):
            with self.subTest(chunk_size=size):
                counter = languages.LanguageCounter()
                for start in range(0, len(text), size):
                    counter.feed(text[start:start + size])
                self.assertEqual(counter.close(), expected)

    def test_links_identifiers_and_layer_labels_do_not_distort_language_shares(self):
        text = ("[Design Page] " + ENGLISH + "\n"
                "[Layer 2] ImageGallery11 ATTRIBUTE_MAP src/components/file.ts getText\n"
                "[Layer 3] <@U012345> :wave: [COMPANY] " + RUSSIAN + "\n"
                "https://example.test/path name@example.test\n")
        counter = languages.LanguageCounter(path="Design/text_layers.txt", fmt="txt")
        counter.feed(text)
        self.assertEqual(counter.close(), {"en": 72, "ru": 68})
        self.assertEqual(sum(counter.close().values()) + counter.excluded_letters, languages.letters(text))

    def test_real_latin_is_preserved_and_uncertain_repetition_stays_unknown(self):
        latin = "Lorem ipsum dolor sit amet, consectetur adipiscing elit."
        [row] = scan_text("prose.txt", latin + "\nText Text Text Text Text Text Text Text")
        self.assertEqual(row.language_counts, {"la": languages.letters(latin), "unknown": 32})

    def test_markdown_code_counts_tokens_but_is_excluded_from_language_shares(self):
        text = ENGLISH + "\n```python\n" + RUSSIAN + "\n```\n`" + RUSSIAN + "`\n"
        [row] = scan_text("notes.md", text)
        self.assertEqual(row.language_counts, {"en": 72})
        self.assertGreater(row.clean_text_tokens, tokens.count_text(ENGLISH))
        self.assertGreater(row.language_excluded_letters, 0)

    def test_figma_scene_graph_only_contributes_visible_characters_to_clean_text(self):
        payload = json.dumps({"schema": "design-v1", "node": {"type": "FRAME", "name": ENGLISH,
                            "fontFamily": "SomeFontName", "children": [
                                {"type": "TEXT", "name": ENGLISH, "characters": RUSSIAN},
                                {"type": "VECTOR", "path": "M0 0 L100 100", "x": 123456789}]}})
        [row] = scan_text("Figma/Design/screens/screen-01.json", payload)
        self.assertEqual(row.language_counts, {"ru": 68})
        self.assertEqual(row.clean_text_tokens, tokens.count_text(RUSSIAN + "\n"))
        self.assertEqual(row.text_tokens, tokens.count_text(payload))

    def test_clean_fields_and_attachments_are_analyzed_without_metadata(self):
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            archive.writestr("messages.json", json.dumps({"text": RUSSIAN, "metadata": {"text": ENGLISH * 10}}))
            archive.writestr("attachments/note.txt", ENGLISH)
        rows = scan_text("source/export.zip", data.getvalue())
        self.assertEqual([row.language_counts for row in rows], [{"ru": 68}, {"en": 72}])
        self.assertTrue(rows[1].is_attachment)
        _, total = summarize(rows, "source")
        self.assertEqual(total["language_letters"], 140)

    def test_weighted_source_total_includes_duplicates(self):
        rows = scan_text("source/russian.txt", RUSSIAN)
        rows += scan_text("source/english.txt", (ENGLISH + "\n") * 10)
        rows += scan_text("source/copy.txt", RUSSIAN)
        groups, total = summarize(rows, "source")
        self.assertEqual(total["language_letters"], 856)
        self.assertAlmostEqual(total["ru_percent"], 100 * 136 / 856, places=5)
        self.assertEqual(groups[0]["en_percent"], total["en_percent"])

    def test_failed_clean_parse_does_not_leave_partial_language_counts(self):
        text = '{"text":' + json.dumps(RUSSIAN) + ',broken}'
        [row] = scan_text("broken.json", text)
        self.assertFalse(row.clean_counted)
        self.assertFalse(row.language_counts)
        self.assertGreater(row.text_tokens, 0)

    def test_email_uses_one_body_and_counts_attachment_separately(self):
        message = EmailMessage()
        message["Subject"] = ENGLISH * 10
        message.set_content(RUSSIAN)
        message.add_alternative("<p>" + RUSSIAN + "</p>", subtype="html")
        message.add_attachment(ENGLISH.encode(), maintype="text", subtype="plain", filename="note.txt")
        rows = scan_text("mail.eml", message.as_bytes())
        self.assertEqual([row.language_counts for row in rows], [{"ru": 68}, {"en": 72}])

    def test_xlsx_and_document_content_reach_language_detector(self):
        book = Workbook()
        book.active.title = "Sheet1"
        book.active.append(["id", "description"])
        book.active.append([ENGLISH * 10, RUSSIAN])
        workbook = io.BytesIO()
        book.save(workbook)
        document = io.BytesIO()
        with zipfile.ZipFile(document, "w") as archive:
            archive.writestr("word/document.xml", '<document><p><t>' + RUSSIAN + '</t></p></document>')
            archive.writestr("docProps/core.xml", '<properties><title>' + ENGLISH * 10 + '</title></properties>')
        [sheet] = scan_text("table.xlsx", workbook.getvalue(), languages_only=True)
        [doc] = scan_text("document.docx", document.getvalue(), languages_only=True)
        self.assertEqual(sheet.language_counts, {"ru": 68, "unknown": 11})  # Column header: description.
        self.assertEqual(doc.language_counts, {"ru": 68})


class FastPathEquivalenceTest(unittest.TestCase):
    """Speed-ups must give exactly the results of the straightforward implementations."""

    ALPHABET = ("abcXYZ éßñ АБВгдё 中文字 かな 한글 \U00017000\U00017001 0129 _-./+ \t\n\x00\x01\x1b\x7f "
                " 😀 ़ ٢")

    @staticmethod
    def reference_script_runs(text):
        start, previous = 0, ""
        for index, character in enumerate(text):
            if not character.isalpha():
                continue
            script = languages._script(character)
            if previous and script != previous:
                yield previous, text[start:index]
                start = index
            previous = script
        if previous:
            yield previous, text[start:]

    def random_texts(self, count=3000):
        import random

        generator = random.Random(5)
        for _ in range(count):
            yield "".join(generator.choice(self.ALPHABET) for _ in range(generator.randint(0, 40)))

    def test_script_runs_match_character_scan(self):
        for text in self.random_texts():
            self.assertEqual(list(languages._script_runs(text)), list(self.reference_script_runs(text)), repr(text))

    def test_control_ratio_matches_character_scan(self):
        from token_counter.detect import _control_ratio

        for text in self.random_texts():
            bad = sum(1 for ch in text if ord(ch) < 32 and ch not in "\t\n\r\f\v\b\x1b")
            self.assertEqual(_control_ratio(text), bad / len(text) if text else 0.0, repr(text))

    def test_batched_and_cached_detection_equal_one_by_one_detection(self):
        texts = [RUSSIAN, ENGLISH, RUSSIAN.rstrip(".") + " " + ENGLISH, "Short", ENGLISH + " " + "x" * 30,
                 "Bonjour, cette phrase est écrite en français pour vérifier la langue du document.", RUSSIAN]

        def one_by_one(text):
            counter = languages.LanguageCounter()
            counter.feed(text)
            return counter.close()

        expected = [one_by_one(text) for text in texts]
        for size in (1, 3, 1000):
            with self.subTest(batch=size), mock.patch.object(languages, "BATCH_FRAGMENTS", size), \
                 mock.patch.object(languages._local, "cache", {}):
                with languages.batched():
                    counters = [languages.LanguageCounter() for _ in texts]
                    results = []
                    for counter, text in zip(counters, texts):
                        counter.feed(text)
                        results.append(counter.close())
                self.assertEqual([list(r.items()) for r in results], [list(e.items()) for e in expected])
        codes = languages._detect(texts)
        self.assertEqual(codes, [languages._decision(languages.detector().compute_language_confidence_values(t))
                                 for t in texts])

    def test_near_threshold_scores_are_recomputed_one_by_one(self):
        fake = mock.Mock()
        fake.compute_language_confidence_values_in_parallel.return_value = [[mock.Mock(value=0.5 + 1e-12)]] * 2
        fake.compute_language_confidence_values.return_value = []
        with mock.patch.object(languages._local, "cache", {}), mock.patch.object(languages, "detector", lambda: fake):
            self.assertEqual(languages._detect(["first text", "second text"]), ["unknown", "unknown"])
        self.assertEqual(fake.compute_language_confidence_values.call_count, 2)

    def test_cache_eviction_keeps_batch_results_and_reuses_repeated_text(self):
        fake = mock.Mock()
        fake.compute_language_confidence_values.return_value = []
        fake.compute_language_confidence_values_in_parallel.side_effect = lambda texts: [[] for _ in texts]
        with mock.patch.object(languages._local, "cache", OrderedDict()), \
             mock.patch.object(languages, "CACHE_FRAGMENTS", 2), \
             mock.patch.object(languages, "detector", lambda: fake):
            self.assertEqual(languages._detect(["a", "b", "c", "a"]), ["unknown"] * 4)
            self.assertEqual(len(languages._cache()), 2)
            self.assertEqual(languages._detect(["b", "c", "b"]), ["unknown"] * 3)
            self.assertEqual(fake.compute_language_confidence_values_in_parallel.call_count, 1)
            self.assertEqual(languages._detect(["a"]), ["unknown"])
            fake.compute_language_confidence_values.assert_called_once_with("a")


class LanguageReportTest(unittest.TestCase):
    def test_all_formats_have_matching_weighted_percentages(self):
        rows = scan_text("source/ru.txt", RUSSIAN) + scan_text("source/en.txt", ENGLISH)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for suffix in ("json", "xlsx", "csv", "md"):
                write_report(rows, root / ("report." + suffix), with_base64=False)
            payload = json.loads((root / "report.json").read_text())
            self.assertEqual(payload["files"][0]["language_counts"], {"ru": 68})
            self.assertEqual(payload["total"]["language_letters"], 140)
            self.assertIn("ru_percent", payload["definitions"])
            with (root / "report.csv").open(encoding="utf-8-sig", newline="") as stream:
                records = list(csv.DictReader(stream))
            self.assertEqual(float(records[-1]["ru_percent"]), payload["total"]["ru_percent"])
            book = load_workbook(root / "report.xlsx", data_only=True)
            try:
                self.assertEqual(book.sheetnames, ["sources", "files", "categories", "languages"])
                for name in ("sources", "files", "categories"):
                    sheet = book[name]
                    headers = [cell.value for cell in sheet[1]]
                    index = headers.index("ru_percent") + 1
                    cell = sheet.cell(sheet.max_row, index)
                    self.assertEqual(cell.value, payload["total"]["ru_percent"])
                    self.assertEqual(cell.number_format, '0.00"%"')
                    self.assertIsNotNone(sheet.cell(1, index).comment)
                self.assertEqual(book["languages"]["C2"].value, 72)
                self.assertIn("language_letters", (root / "report.md").read_text())
            finally:
                book.close()

    def test_no_text_still_produces_a_valid_language_report(self):
        rows = scan_text("empty.txt", "")
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "report.json"
            write_report(rows, out, with_base64=False, with_languages=True, languages_only=True)
            payload = json.loads(out.read_text())
        self.assertEqual(payload["languages"], [])
        self.assertEqual(payload["total"]["unknown_percent"], 0)
        self.assertNotIn("clean_tokens", payload["total"])

    def test_language_only_hides_token_columns_in_every_format(self):
        rows = scan_text("mixed.txt", RUSSIAN + "\n" + ENGLISH, languages_only=True)
        with tempfile.TemporaryDirectory() as tmp:
            for suffix in ("json", "csv", "md", "xlsx"):
                with self.subTest(format=suffix):
                    out = Path(tmp) / ("languages." + suffix)
                    write_report(rows, out, with_base64=False, languages_only=True)
                    if suffix == "xlsx":
                        book = load_workbook(out, read_only=True)
                        try:
                            for sheet in book.worksheets[:3]:
                                header = next(sheet.values)
                                self.assertIn("ru_percent", header)
                                self.assertNotIn("clean_tokens", header)
                        finally:
                            book.close()
                    else:
                        text = out.read_text(encoding="utf-8-sig")
                        self.assertIn("ru_percent", text)
                        self.assertNotIn("clean_tokens", text)


class OfflineAnalysisTest(unittest.TestCase):
    def test_parallel_language_scan_matches_single_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inputs = root / "inputs"
            inputs.mkdir()
            for name, content in {
                "english.txt": ENGLISH * 3,
                "russian.txt": RUSSIAN * 3,
                "mixed.txt": ENGLISH + "\n" + RUSSIAN,
                "short.txt": "Hi!",
            }.items():
                (inputs / name).write_text(content)
            reports = []
            with contextlib.redirect_stdout(io.StringIO()):
                for workers in (1, 3):
                    out = root / f"languages-{workers}.json"
                    self.assertEqual(main(["--path", str(inputs), "--out", str(out),
                                           "--languages-only", "--workers", str(workers)]), 0)
                    reports.append(json.loads(out.read_text()))
            self.assertEqual(reports[0]["total"], reports[1]["total"])
            self.assertEqual([(r["file"], r["language_counts"]) for r in reports[0]["files"]],
                             [(r["file"], r["language_counts"]) for r in reports[1]["files"]])

    def test_cli_is_local_and_language_only_does_not_need_a_tokenizer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            file = root / "mixed.txt"
            file.write_text(RUSSIAN + "\n" + ENGLISH + "\nhttps://private.example.invalid/no-upload")
            with contextlib.ExitStack() as stack:
                connect = stack.enter_context(mock.patch.object(socket.socket, "connect", side_effect=AssertionError("network")))
                connect_ex = stack.enter_context(mock.patch.object(socket.socket, "connect_ex", side_effect=AssertionError("network")))
                stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                for only in (True, False):
                    with self.subTest(languages_only=only):
                        out = root / ("languages.json" if only else "count.json")
                        args = ["--path", str(file), "--out", str(out)]
                        if only:
                            args.append("--languages-only")
                        with contextlib.ExitStack() as mode:
                            mode.enter_context(mock.patch.object(tokens, "_encoding", None))
                            if only:
                                encoder = mode.enter_context(mock.patch.object(tokens, "encoding", side_effect=AssertionError("tokenizer")))
                                mode.enter_context(mock.patch.dict(os.environ, {"TIKTOKEN_CACHE_DIR": str(root / "absent")}))
                            self.assertEqual(main(args), 0)
                            if only:
                                encoder.assert_not_called()
                        payload = json.loads(out.read_text())
                        self.assertEqual(payload["total"]["language_letters"], 140)
                        self.assertEqual("clean_tokens" in payload["total"], not only)
                connect.assert_not_called()
                connect_ex.assert_not_called()

    def test_missing_or_corrupt_vocabulary_fails_without_downloading(self):
        with tempfile.TemporaryDirectory() as tmp:
            for corrupt in (False, True):
                if corrupt:
                    import hashlib

                    key = hashlib.sha1(tokens._VOCABULARY_URL.encode()).hexdigest()
                    (Path(tmp) / key).write_bytes(b"invalid vocabulary")
                with mock.patch.object(tokens, "_encoding", None), \
                     mock.patch.dict(os.environ, {"TIKTOKEN_CACHE_DIR": tmp}), \
                     mock.patch.object(tokens.tiktoken, "get_encoding") as get_encoding:
                    with self.assertRaisesRegex(RuntimeError, "make setup"):
                        tokens.encoding()
                    get_encoding.assert_not_called()

    def test_setup_and_analysis_share_a_persistent_cache_outside_the_temp_folder(self):
        env = {k: v for k, v in os.environ.items() if k not in ("TIKTOKEN_CACHE_DIR", "DATA_GYM_CACHE_DIR")}
        with tempfile.TemporaryDirectory() as home:
            seen = []
            with mock.patch.dict(os.environ, env, clear=True), \
                 mock.patch.object(Path, "home", return_value=Path(home)), \
                 mock.patch.object(tokens, "_encoding", None), \
                 mock.patch.object(tokens.tiktoken, "get_encoding",
                                   side_effect=lambda name: seen.append(os.environ.get("TIKTOKEN_CACHE_DIR"))):
                tokens.prepare_encoding()
                # The vocabulary was not downloaded into the empty home cache, so analysis must not find one.
                with self.assertRaisesRegex(RuntimeError, "make setup"):
                    tokens.encoding()
            self.assertEqual(seen, [str(Path(home) / ".cache" / "tiktoken")])


if __name__ == "__main__":
    unittest.main()
