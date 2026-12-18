import base64
import io
import json
import os
import random
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from token_counter import tokens  # noqa: E402
from token_counter.core import Options, Row, Source  # noqa: E402
from token_counter.report import source_of, summarize, write_report  # noqa: E402
from token_counter.scanner import scan  # noqa: E402

ENC = tokens.encoding()
WORDS = ["hello", "Привет", " мир", "don't", "123456", "  ", "\n", "\n\n", " /path/x", '{"a":1}', "},\n",
         "\r\n", "\t", "émoji 😀", "ABCdef", "_x", "+y", "// c", "'s", "...", " ", "½"]


def direct(text: str) -> int:
    return len(ENC.encode_ordinary(text))


class ChunkedCountingTest(unittest.TestCase):
    def test_every_cut_point_preserves_count(self):
        rng = random.Random(7)
        for _ in range(3000):
            text = "".join(rng.choice(WORDS) for _ in range(rng.randint(3, 40)))
            for rx in (tokens._NEWLINE_CUT, tokens._PUNCT_CUT):
                for m in rx.finditer(text):
                    cut = m.end()
                    if 0 < cut < len(text):
                        self.assertEqual(direct(text[:cut]) + direct(text[cut:]), direct(text), repr(text))

    def test_streamed_count_equals_whole_text(self):
        rng = random.Random(1)
        for _ in range(200):
            text = "".join(rng.choice(WORDS) for _ in range(rng.randint(50, 3000)))
            with mock.patch.object(tokens, "CHUNK_CHARS", rng.randint(60, 400)):
                counter = tokens.TextCounter()
                i = 0
                while i < len(text):
                    j = i + rng.randint(1, 500)
                    counter.feed(text[i:j])
                    i = j
                self.assertEqual(counter.close(), direct(text))
                self.assertEqual(counter.chars, len(text))

    def test_base64_stream_equals_whole_encoding(self):
        data = random.Random(3).randbytes(100_000)
        with mock.patch.object(tokens, "CHUNK_CHARS", 5000):
            got, chars = tokens.count_base64(io.BytesIO(data), block=3001)
        encoded = base64.b64encode(data).decode()
        self.assertEqual((got, chars), (direct(encoded), len(encoded)))

    def test_image_tokens_match_openai_examples(self):
        self.assertEqual(tokens.image_tokens(1024, 1024), 765)
        self.assertEqual(tokens.image_tokens(2048, 4096), 1105)
        self.assertEqual(tokens.image_tokens(4096, 8192, "low"), 85)

    def test_image_tiles_use_documented_rounding_and_do_not_enlarge_small_images(self):
        for w, h, expected in ((256, 256, 255), (512, 512, 255), (513, 512, 425),
                               (769, 1026, 765), (2049, 2734, 765), (300, 6000, 765)):
            with self.subTest(dimensions=(w, h)):
                self.assertEqual(tokens.image_tokens(w, h), expected)
                self.assertEqual(tokens.image_tokens(h, w), expected)
                self.assertEqual(tokens.image_tokens(w, h, "low"), 85)
        with self.assertRaises(ValueError):
            tokens.image_tokens(0, 1024)

    def test_picture_content_and_compression_do_not_change_vision_tokens(self):
        from PIL import Image

        rows = []
        for fmt, color in (("PNG", "white"), ("JPEG", "black")):
            data = io.BytesIO()
            Image.new("RGB", (769, 1026), color).save(data, format=fmt)
            raw = data.getvalue()
            rows.extend(scan(Source(f"image.{fmt.lower()}", f"image.{fmt.lower()}", len(raw), data=raw), Options()))
        self.assertNotEqual(rows[0].size, rows[1].size)
        self.assertEqual([row.image_tokens for row in rows], [765, 765])
        self.assertEqual([row.text_tokens for row in rows], [0, 0])

    def test_embedded_image_is_included_once_in_attachment_totals(self):
        from PIL import Image

        image = io.BytesIO()
        Image.new("RGB", (769, 1026), "white").save(image, format="PNG")
        document = io.BytesIO()
        with zipfile.ZipFile(document, "w") as archive:
            archive.writestr("word/document.xml", '<document><p><t>Hello</t></p></document>')
            archive.writestr("word/media/image1.png", image.getvalue())
        raw = document.getvalue()
        [row] = scan(Source("attachments/doc.docx", "doc.docx", len(raw), data=raw), Options())
        self.assertEqual((row.images, row.image_tokens), (1, 765))
        self.assertEqual(row.clean_with_attachments, row.clean_text_tokens + 765)
        self.assertEqual(row.attachment_tokens, row.text_tokens + 765)


class ScanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def scan_file(self, name: str, **opts):
        return scan(Source.from_file(self.dir / name, name), Options(**opts))

    def test_cp1251_text_is_counted_verbatim(self):
        text = "Привет, мир! Строка для подсчёта.\n" * 30
        (self.dir / "ru.txt").write_bytes(text.encode("cp1251"))
        [row] = self.scan_file("ru.txt")
        self.assertEqual(row.text_tokens, direct(text))

    def test_archive_members_become_rows(self):
        payload = json.dumps({"id": 1, "meta": {"k": "v"}, "text": "service fields count too"}, ensure_ascii=False)
        inner = io.BytesIO()
        with zipfile.ZipFile(inner, "w") as z:
            z.writestr("deep.md", "# nested")
        with zipfile.ZipFile(self.dir / "a.zip", "w") as z:
            z.writestr("data.json", payload)
            z.writestr("nested.zip", inner.getvalue())
            z.writestr("__MACOSX/._data.json", b"junk")
        rows = {r.path: r for r in self.scan_file("a.zip")}
        self.assertEqual(set(rows), {"a.zip!/data.json", "a.zip!/nested.zip!/deep.md", "a.zip!/__MACOSX/._data.json"})
        self.assertFalse(rows["a.zip!/__MACOSX/._data.json"].counted)
        self.assertEqual(rows["a.zip!/data.json"].text_tokens, direct(payload))
        self.assertEqual(rows["a.zip!/nested.zip!/deep.md"].text_tokens, direct("# nested"))

    def test_unparseable_file_has_no_tokens(self):
        raw = b"%PDF-1.4\ngarbage"
        (self.dir / "broken.pdf").write_bytes(raw)
        [row] = self.scan_file("broken.pdf")
        self.assertEqual((row.chars, row.total_tokens, row.base64_tokens), (0, 0, None))
        self.assertIn("not parsed", row.note)

    def test_media_stays_out_of_totals_and_base64_goes_to_its_column(self):
        raw = b"ID3\x04\x00" + random.Random(5).randbytes(30_000)
        (self.dir / "talk.mp3").write_bytes(raw)
        [row] = self.scan_file("talk.mp3")
        self.assertEqual((row.category, row.chars, row.total_tokens, row.base64_tokens), ("media", 0, 0, None))
        [row] = self.scan_file("talk.mp3", base64=True)
        self.assertEqual(row.total_tokens, 0)
        self.assertEqual(row.base64_tokens, direct(base64.b64encode(raw).decode()))

    @unittest.skipIf(not hasattr(os, "geteuid") or os.geteuid() == 0, "POSIX permissions required")
    def test_unreadable_file_is_reported_as_error(self):
        path = self.dir / "locked.bin"
        path.write_bytes(b"\x00\x01" * 100)
        path.chmod(0)
        try:
            [row] = self.scan_file("locked.bin", base64=True)
        finally:
            path.chmod(0o600)
        self.assertEqual((row.method, row.total_tokens, row.base64_tokens), ("error", 0, None))
        self.assertIn("unreadable", row.note)


class ReportTest(unittest.TestCase):
    ROWS = [
        Row("Drive/a/doc.txt", "text", "txt", "whole file as text (utf-8)", 10, chars=40, text_tokens=10),
        Row("Drive/video.mp4", "media", "mp4", "tokens not counted", 5000, counted=False),
        Row("slack.zip!/general/1.json", "json", "json", "whole file as text (utf-8)", 30, chars=90, text_tokens=30),
        Row("slack.zip!/pic.png", "image", "png", "image", 20, images=1, image_tokens=85),
        Row("notes.md", "markdown", "md", "whole file as text (utf-8)", 3, chars=12, text_tokens=3),
    ]

    def test_source_is_the_top_level_folder_or_file(self):
        self.assertEqual(source_of("Drive/a/b.txt"), "Drive/")
        self.assertEqual(source_of("slack.zip!/x/y.json"), "slack.zip")
        self.assertEqual(source_of("dir/x.zip!/y.txt"), "dir/")
        self.assertEqual(source_of("notes.md"), "notes.md")

    def test_sources_summary_counts_tokens_and_uncounted_files(self):
        summary, total = summarize(self.ROWS, "source")
        by = {s["source"]: s for s in summary}
        self.assertEqual([s["source"] for s in summary], ["slack.zip", "Drive/", "notes.md"])
        self.assertEqual((by["Drive/"]["files"], by["Drive/"]["total_tokens"], by["Drive/"]["not_counted"]), (2, 10, 1))
        self.assertEqual((by["slack.zip"]["total_tokens"], by["slack.zip"]["images"]), (115, 1))
        self.assertEqual((total["files"], total["total_tokens"], total["not_counted"]), (5, 128, 1))

    def test_clean_totals_skip_byte_identical_copies(self):
        from token_counter.report import mark_duplicates
        rows = [Row(f"Drive/{n}.json", "json", "json", "whole file as text (utf-8)", 9, text_tokens=30,
                    clean_text_tokens=20, image_tokens=5, checksum="same") for n in ("a", "b")]
        rows.append(Row("Other/a.json", "json", "json", "whole file as text (utf-8)", 9, text_tokens=30,
                        clean_text_tokens=20, checksum="same"))
        mark_duplicates(rows)
        _, total = summarize(rows, "source", with_languages=False)
        self.assertEqual((total["clean_tokens"], total["clean_with_attachments"]), (40, 45))
        self.assertEqual(total["unique_clean_with_attachments"], total["clean_with_attachments"])
        self.assertEqual((total["dirty_tokens"], total["dirty_with_attachments"]), (90, 100))
        self.assertEqual((total["duplicate_files"], total["duplicate_tokens"]), (1, 35))

    def test_xlsx_has_sources_then_files_then_categories(self):
        from openpyxl import load_workbook

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "r.xlsx"
            write_report(self.ROWS, out, with_base64=False)
            wb = load_workbook(out, read_only=True)
            sheets = {ws.title: [list(r) for r in ws.iter_rows(values_only=True)] for ws in wb.worksheets}
            wb.close()
        self.assertEqual(list(sheets), ["sources", "files", "categories"])
        self.assertEqual(sheets["sources"][0][0], "source")
        self.assertEqual(sheets["sources"][-1][:2], ["TOTAL", 5])
        self.assertEqual([r[0] for r in sheets["files"][1:-1]],
                         ["a/doc.txt", "Drive/video.mp4", "slack.zip!/general/1.json", "slack.zip!/pic.png", "notes.md"])
        self.assertEqual(sheets["categories"][0][0], "category")


if __name__ == "__main__":
    unittest.main()
