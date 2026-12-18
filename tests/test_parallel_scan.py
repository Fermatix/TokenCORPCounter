import contextlib
import io
import json
import tempfile
import unittest
import zipfile
from concurrent.futures import Future
from email.message import EmailMessage
from pathlib import Path
from unittest import mock

from token_counter import cli
from token_counter.core import Options, Row


class ParallelScanTest(unittest.TestCase):
    def test_default_limits_model_copies_and_allows_explicit_workers(self):
        for cpus, expected in ((None, 1), (1, 1), (2, 2), (12, 3), (64, 3)):
            with self.subTest(cpus=cpus), mock.patch.object(cli.os, "cpu_count", return_value=cpus):
                args = cli._parse_args(["--path", "."])
                self.assertEqual(args.workers, expected)
                self.assertTrue(args.languages)
                self.assertEqual(cli._parse_args(["--path", ".", "--workers", "8"]).workers, 8)

    def test_queue_is_bounded_and_every_file_is_returned(self):
        files = [(Path(f"{i}.txt"), str(i)) for i in range(100)]
        submitted, received = [], []
        workers = 3
        opts = Options()

        def submit(function, file, rel, options, depth):
            self.assertIs(function, cli._scan_file)
            self.assertIs(options, opts)
            self.assertEqual(depth, 2)
            submitted.append(int(rel))
            self.assertLessEqual(len(submitted) - len(received), workers * 2)
            future = Future()
            future.set_result([Row(rel, "text", "txt", "text", 0)])
            return future

        pool = mock.Mock()
        pool.submit.side_effect = submit
        with mock.patch.object(cli, "_size", side_effect=lambda path: int(path.stem) % 7):
            for index, rows in cli._scan_files(pool, files, opts, 2, workers):
                if not received:
                    self.assertEqual(len(submitted), workers * 2)
                received.append(index)
                self.assertEqual(rows[0].path, files[index][1])
        self.assertEqual(submitted, sorted(range(len(files)), key=lambda i: -(i % 7)))
        self.assertEqual(sorted(received), list(range(len(files))))

    def test_full_parallel_report_matches_single_worker_with_archive_and_metadata(self):
        english = "This is a sufficiently long English sentence about preparing documents for a project."
        russian = "Это достаточно длинный русский текст для проверки определения языка документа."
        french = "Bonjour, cette phrase est écrite en français pour vérifier la langue du document."
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inputs = root / "inputs"
            source = inputs / "source"
            source.mkdir(parents=True)
            (source / "a.txt").write_text((english + "\n") * 20, encoding="utf-8")
            (source / "b.json").write_text(json.dumps({"text": russian}), encoding="utf-8")
            (source / "c.py").write_text("# " + english, encoding="utf-8")
            message = EmailMessage()
            message["From"] = "person@example.test"
            message["Date"] = "Tue, 02 Jan 2024 10:00:00 +0000"
            message["Message-ID"] = "<1@example.test>"
            message.set_content(russian)
            message.add_attachment(french.encode(), maintype="text", subtype="plain", filename="note.txt")
            with zipfile.ZipFile(source / "export.zip", "w") as archive:
                archive.writestr("mail.eml", message.as_bytes())
                archive.writestr("copy.txt", english)
            reports = []
            with contextlib.redirect_stdout(io.StringIO()):
                for flags in (["--workers", "1"], []):
                    out = root / f"report-{len(reports)}.json"
                    self.assertEqual(cli.main(["--path", str(inputs), "--out", str(out),
                                               "--metadata-depth", "2", *flags]), 0)
                    report = json.loads(out.read_text(encoding="utf-8"))
                    report["metadata"].pop("generated_at")
                    reports.append(report)
            self.assertEqual(reports[0], reports[1])
            self.assertGreater(len(reports[1]["files"]), 4)
            for code in ("en", "ru", "fr"):
                self.assertGreater(reports[1]["total"][f"{code}_percent"], 0)
            self.assertTrue(any(row["emails"] for row in reports[1]["metadata"]["rows"]))


if __name__ == "__main__":
    unittest.main()
