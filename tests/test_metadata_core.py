"""Metadata table core: facts, attachment rule, table rows and report outputs (synthetic data only)."""

from __future__ import annotations

import copy
import csv
import json
import tempfile
import unittest
from pathlib import Path

from token_counter import cli
from token_counter.core import Row
from token_counter.metadata.extract import inner_path, is_attachment
from token_counter.metadata.facts import Facts, to_day
from token_counter.metadata.schema import KEYS, SCHEMA
from token_counter.metadata.table import build_rows, payload
from token_counter.report import write_report


class FactsTest(unittest.TestCase):
    def test_all_unique_gaps_survive_recording_and_merging(self):
        # A shared prefix also catches accidental deduplication after shortening a note.
        notes = ["Export gap " + "x" * 220 + f" {index}" for index in range(90)]
        a, b = Facts(), Facts()
        for note in notes[:60]:
            a.gap(note)
            a.gap(note)
        for note in notes[30:]:
            b.gap(note)
        a.merge(b)
        a.merge(b)
        self.assertEqual(a.notes, notes)
        self.assertTrue(a.partial)

    def test_dates(self):
        self.assertEqual(str(to_day("2024-01-02T03:04:05.000+0000")), "2024-01-02")
        self.assertEqual(str(to_day("2024-01-01T23:30:00-02:00")), "2024-01-02")
        self.assertEqual(str(to_day(1704164645000)), "2024-01-02")
        self.assertEqual(str(to_day("1704164645.000100")), "2024-01-02")
        self.assertEqual(str(to_day("2024-01-02T23:04:05")), "2024-01-02")  # no zone: taken as written
        for bad in ("soon", None, True, 0, "1970-01-01T00:00:00Z"):
            self.assertIsNone(to_day(bad), bad)

    def test_unique_merge_and_people(self):
        a, b = Facts(), Facts()
        a.unique("slack", "message", "C1/1.0")
        b.unique("slack", "message", "C1/1.0")
        b.unique("slack", "message", "C1/2.0")
        a.count("slack", "message")  # a record without an ID
        a.unique("slack", "message_author", "U1")
        b.unique("telegram", "message_author", "U1")
        a.created("2024-01-02T00:00:00Z")
        b.created("2023-12-31T00:00:00Z")
        b.created("no date")
        a.merge(b)
        self.assertEqual(a.value("message"), 3)
        self.assertIsNone(a.value("message_author", single_platform=True))
        self.assertEqual(a.value("message_author"), 2)
        self.assertIsNone(a.value("task"))
        self.assertEqual((a.first, a.last, a.dated, a.undated), ("2023-12-31", "2024-01-02", 2, 1))
        with self.assertRaises(ValueError):
            a.count("slack", "unknown_entity")

    def test_attachment_rule(self):
        self.assertEqual(inner_path("mm.zip!/files/f1/a.txt"), "files/f1/a.txt")
        self.assertEqual(inner_path("Drive/docs/a.txt"), "docs/a.txt")
        mm, figma, yt = {"mattermost"}, {"figma"}, {"youtrack"}
        self.assertTrue(is_attachment("mm.zip!/files/f1/a.txt", False, mm))
        # An ordinary files/ folder is main content unless the exporter layout was recognized.
        self.assertFalse(is_attachment("Drive/docs/files/2024/report.docx", False))
        self.assertFalse(is_attachment("repo.zip!/src/files/util/helpers.py", False, figma))
        self.assertFalse(is_attachment("mm.zip!/files.jsonl", False, mm))
        self.assertFalse(is_attachment("figma.zip!/files/KEY/comments.jsonl", False, figma | mm))
        self.assertTrue(is_attachment("figma.zip!/files/KEY/thumbnail", False, figma))
        self.assertTrue(is_attachment("yt.zip!/issues/2-1/files/9-1/a.pdf", False, yt))
        self.assertTrue(is_attachment("Export/Вложения/a.pdf", False))
        self.assertFalse(is_attachment("Export/docs/a.pdf", False))
        self.assertTrue(is_attachment("Export/docs/a.png", True))


class TableTest(unittest.TestCase):
    def test_rows_roles_and_empty_cells(self):
        facts = Facts()
        facts.unique("jira", "task", "1")
        facts.created("2024-03-01T00:00:00Z")
        main = Row("src.zip!/issues.jsonl", "json", "jsonl", "text", 100, chars=40, text_tokens=10,
                   clean_text_tokens=6, meta=facts)
        attachment = Row("src.zip!/attachments/1-a.pdf", "pdf", "pdf", "pdf", 50, chars=20, text_tokens=5,
                         clean_text_tokens=4, is_attachment=True)
        other = Row("Drive/a.txt", "text", "txt", "text", 7, chars=7, text_tokens=2, clean_text_tokens=2)
        rows = build_rows([main, attachment, other], stage="original")
        self.assertEqual([r["source"] for r in rows], ["Drive/", "src.zip"])
        drive, src = rows
        self.assertEqual(list(src), KEYS)
        self.assertEqual((src["base_files"], src["attachment_files"], src["base_bytes"], src["attachment_bytes"]),
                         (1, 1, 100, 50))
        self.assertEqual((src["clean_base_tokens"], src["raw_base_tokens"], src["base_characters"]), (6, 10, 40))
        self.assertEqual((src["clean_tokens_with_attachments"], src["raw_tokens_with_attachments"]), (10, 15))
        self.assertEqual((src["tasks"], src["start_date"], src["dated_records"], src["platforms"]),
                         (1, "2024-03-01", 1, "jira"))
        self.assertEqual((src["data_type"], src["stage"]), ("Task tracker", "original"))
        # Nothing recognized: activity columns stay empty, not zero.
        self.assertIsNone(drive["tasks"])
        self.assertIsNone(drive["start_date"])
        self.assertIsNone(drive["export_status"])


class TypeAndViewTest(unittest.TestCase):
    def test_type_from_records_or_file_types(self):
        from token_counter.metadata.schema import view_rows

        chat = Facts()
        chat.unique("slack", "message", "C/1")
        rows = build_rows([
            Row("Chat/day.json", "json", "json", "text", 10, meta=chat),
            Row("Chat/voice.ogg", "media", "ogg", "media", 10, is_attachment=True),
            Row("Drive/a.docx", "document", "docx", "docx", 10), Row("Drive/b.pdf", "pdf", "pdf", "pdf", 10),
            Row("Drive/c.json", "json", "json", "text", 10),
            Row("Calls/a.mp3", "media", "mp3", "media", 10, is_attachment=True),
            Row("Misc/a.bin", "binary", "bin", "binary", 10, is_attachment=True),
            Row("calls/2024-01-02.txt", "text", "txt", "text", 10),
        ])
        by = {r["source"]: r for r in rows}
        self.assertEqual((by["Chat/"]["data_type"], by["Chat/"]["detected_by"]), ("Messenger", "records"))
        self.assertEqual((by["Drive/"]["data_type"], by["Drive/"]["detected_by"], by["Drive/"]["document_files"]),
                         ("Documents", "file types", 2))
        self.assertEqual(by["Calls/"]["data_type"], "Calls & meetings")
        self.assertEqual(by["Misc/"]["data_type"], "Files")
        self.assertEqual((by["calls/"]["data_type"], by["calls/"]["detected_by"]), ("Calls & meetings", "source name"))
        self.assertEqual([r["source"] for r in view_rows("Messengers", rows)], ["Chat/"])
        self.assertEqual([r["source"] for r in view_rows("Documents & Wikis", rows)], ["Drive/"])
        # Media inside a chat export also shows up among audio and video.
        self.assertEqual([r["source"] for r in view_rows("Calls & meetings", rows)], ["Calls/", "Chat/", "calls/"])
        self.assertEqual(set(view_rows("Messengers", rows)[0]), {"source", "platforms", "chats", "messages",
                         "threads", "replies", "message_participants", "message_attachments", "start_date",
                         "end_date"})

    def test_view_sheets_in_xlsx(self):
        from openpyxl import load_workbook

        tmp = Path(tempfile.mkdtemp())
        (tmp / "in" / "Chat" / "general").mkdir(parents=True)
        (tmp / "in" / "Chat" / "general" / "2024-01-02.json").write_text(json.dumps([
            {"type": "message", "user": "U1", "text": "hi", "ts": "1704164645.000100"}]), encoding="utf-8")
        (tmp / "in" / "Drive").mkdir()
        (tmp / "in" / "Drive" / "a.md").write_text("# Notes\n\ntext\n", encoding="utf-8")
        out = tmp / "r.xlsx"
        self.assertEqual(cli.main(["--path", str(tmp / "in"), "--out", str(out), "--no-languages"]), 0)
        book = load_workbook(out, read_only=True)
        self.assertEqual(book.sheetnames, ["sources", "files", "categories", "Datasets", "Messengers",
                                           "Documents & Wikis", "metadata", "metadata_columns"])
        header, row = list(book["Messengers"].iter_rows(values_only=True))
        self.assertEqual(header[:4], ("Source", "Platforms", "Chats or channels", "Messages"))
        self.assertEqual(row[:4], ("Chat/", "slack", 1, 1))


class DuplicateTest(unittest.TestCase):
    def test_clean_tokens_match_the_sources_sheet(self):
        from token_counter.report import summarize

        a = Row("Box/a.txt", "text", "txt", "text", 5, text_tokens=4, clean_text_tokens=3, checksum="x")
        b = Row("Box/b.txt", "text", "txt", "text", 5, text_tokens=4, clean_text_tokens=3, checksum="x")
        (row,) = build_rows([a, b])
        total = summarize([a, b], "source")[1]
        self.assertEqual((row["clean_tokens_with_attachments"], row["raw_tokens_with_attachments"]),
                         (total["clean_with_attachments"], total["dirty_with_attachments"]))
        self.assertEqual((row["clean_base_tokens"], row["raw_base_tokens"]), (3, 8))


class DepthTest(unittest.TestCase):
    def test_worker_fact_merging_matches_individual_rows_at_each_depth(self):
        rows = []
        for index in range(90):
            facts = Facts()
            facts.unique("slack", "message", index % 20)
            facts.created(f"2024-01-{index % 28 + 1:02}")
            facts.gap(f"Export gap {index}: " + "x" * 220)
            rows.append(Row(f"Box/{index % 2}/file{index}.json", "json", "json", "text", 10, meta=facts))
        for depth in (1, 2, 3):
            with self.subTest(depth=depth):
                expected = build_rows(copy.deepcopy(rows), depth=depth)
                actual = copy.deepcopy(rows)
                for start in range(0, len(actual), 15):
                    cli._merge_file_facts(actual[start:start + 15], depth)
                self.assertEqual(build_rows(actual, depth=depth), expected)

    def test_source_at(self):
        from token_counter.metadata.table import source_at

        self.assertEqual(source_at("a.zip!/slack/x.json", 1), "a.zip")
        self.assertEqual(source_at("a.zip!/slack/x.json", 2), "a.zip!/slack/")
        self.assertEqual(source_at("a.zip!/top.json", 2), "a.zip!/")  # a file stays with its archive
        self.assertEqual(source_at("Folder/sub/x/y.txt", 2), "Folder/sub/")
        self.assertEqual(source_at("file.txt", 3), "file.txt")
        self.assertEqual(source_at("Box/f.txt", 2), "Box/")
        self.assertEqual(source_at("mail.mbox!/00001.eml", 2), "mail.mbox!/")

    def test_rows_split_by_depth(self):
        rows = [Row("Box/a/x.txt", "text", "txt", "text", 1), Row("Box/b/y.txt", "text", "txt", "text", 2)]
        self.assertEqual([r["source"] for r in build_rows(rows)], ["Box/"])
        self.assertEqual([(r["source"], r["total_bytes"]) for r in build_rows(rows, depth=2)],
                         [("Box/a/", 1), ("Box/b/", 2)])


class OutputTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.data = self.tmp / "in"
        (self.data / "notes").mkdir(parents=True)
        (self.data / "notes" / "a.md").write_text("# Title\n\nSome text for the test.\n", encoding="utf-8")

    def run_cli(self, name, *flags):
        out = self.tmp / name
        self.assertEqual(cli.main(["--path", str(self.data), "--out", str(out), "--no-languages", *flags]), 0)
        return out

    def test_json_has_metadata_and_opt_out_keeps_the_rest(self):
        with_meta = json.loads(self.run_cli("a.json", "--stage", "anonymized").read_text(encoding="utf-8"))
        without = json.loads(self.run_cli("b.json", "--no-metadata").read_text(encoding="utf-8"))
        meta = with_meta.pop("metadata")
        self.assertEqual(with_meta, without)
        self.assertEqual(meta["schema"], SCHEMA)
        self.assertEqual(meta["stage"], "anonymized")
        self.assertEqual([c["key"] for c in meta["columns"]], KEYS)
        (row,) = meta["rows"]
        self.assertEqual((row["source"], row["base_files"], row["stage"]), ("notes/", 1, "anonymized"))

    def test_xlsx_and_csv(self):
        from openpyxl import load_workbook

        book = load_workbook(self.run_cli("r.xlsx"), read_only=True)
        self.assertEqual(book.sheetnames[-2:], ["metadata", "metadata_columns"])
        header = next(book["metadata"].iter_rows(values_only=True))
        self.assertEqual(list(header), KEYS)
        out = self.run_cli("r.csv")
        with out.with_name("r.metadata.csv").open(encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(rows[0]["source"], "notes/")
        self.assertFalse(self.run_cli("n.csv", "--no-metadata").with_name("n.metadata.csv").exists())

    def test_no_metadata_xlsx_has_only_the_previous_sheets_and_comments(self):
        from openpyxl import load_workbook

        book = load_workbook(self.run_cli("n.xlsx", "--no-metadata"))
        self.assertEqual(book.sheetnames, ["sources", "files", "categories"])
        self.assertIsNone(book["sources"]["A1"].comment)  # metadata definitions stay on metadata sheets
        book = load_workbook(self.run_cli("m.xlsx"))
        self.assertIn("main content", book["metadata"]["P1"].comment.text + book["metadata"]["O1"].comment.text)

    def test_csv_report_inside_the_input_is_not_counted_again(self):
        out = self.data / "r.csv"
        for _ in range(2):
            self.assertEqual(cli.main(["--path", str(self.data), "--out", str(out), "--no-languages"]), 0)
        with out.with_name("r.metadata.csv").open(encoding="utf-8-sig") as f:
            self.assertEqual([r["source"] for r in csv.DictReader(f)], ["notes/"])

    def test_long_export_gaps_are_preserved_in_all_formats(self):
        from openpyxl import load_workbook

        facts = Facts()
        notes = [f"Gap {index}: " + "x" * 450 for index in range(90)]
        for note in notes:
            facts.gap(note)
        rows = [Row("src/data.txt", "text", "txt", "text", 10, meta=facts)]
        metadata = payload(build_rows(rows), stage=None, languages_only=False)
        expected = "; ".join(notes)
        self.assertEqual(metadata["rows"][0]["export_notes"], expected)
        for suffix in (".json", ".csv", ".md", ".xlsx"):
            with self.subTest(suffix=suffix):
                out = self.tmp / ("full" + suffix)
                write_report(rows, out, False, with_languages=False, metadata=metadata)
                if suffix == ".json":
                    actual = json.loads(out.read_text())["metadata"]["rows"][0]["export_notes"]
                elif suffix == ".csv":
                    with out.with_name("full.metadata.csv").open(encoding="utf-8-sig") as stream:
                        actual = next(csv.DictReader(stream))["export_notes"]
                elif suffix == ".md":
                    self.assertIn(expected, out.read_text())
                    continue
                else:
                    full = out.with_name("full.metadata.json")
                    actual = json.loads(full.read_text())["rows"][0]["export_notes"]
                    book = load_workbook(out, read_only=True)
                    self.addCleanup(book.close)
                    header, record = list(book["metadata"].iter_rows(values_only=True))
                    cell = record[header.index("export_notes")]
                    self.assertEqual(len(cell), 32767)
                    self.assertTrue(cell.endswith(f"[Full export gaps: {full.name}]"))
                self.assertEqual(actual, expected)
                self.assertEqual(metadata["rows"][0]["export_notes"], expected)

    def test_xlsx_keeps_normal_gaps_in_one_cell_without_a_companion(self):
        from openpyxl import load_workbook

        facts = Facts()
        for index in range(60):
            facts.gap(f"Gap {index}: " + "x" * 25)
        rows = [Row("src/data.txt", "text", "txt", "text", 10, meta=facts)]
        metadata = payload(build_rows(rows), stage=None, languages_only=False)
        out = self.tmp / "gaps.xlsx"
        write_report(rows, out, False, with_languages=False, metadata=metadata)
        book = load_workbook(out, read_only=True)
        self.addCleanup(book.close)
        header, record = list(book["metadata"].iter_rows(values_only=True))
        self.assertEqual(record[header.index("export_notes")], metadata["rows"][0]["export_notes"])
        self.assertFalse(out.with_name("gaps.metadata.json").exists())

    def test_xlsx_metadata_companion_inside_input_is_not_counted(self):
        out = self.data / "r.xlsx"
        out.with_name("r.metadata.json").write_text(json.dumps({"rows": [{"export_notes": "x" * 40000}]}))
        self.assertEqual(cli.main(["--path", str(self.data), "--out", str(out), "--no-languages"]), 0)
        from openpyxl import load_workbook

        book = load_workbook(out, read_only=True)
        self.addCleanup(book.close)
        records = list(book["metadata"].iter_rows(values_only=True))
        self.assertEqual([r[0] for r in records[1:]], ["notes/"])

    def test_process_pool_carries_facts(self):
        (self.data / "mail.eml").write_text(
            "From: a@example.com\nDate: Tue, 02 Jan 2024 10:00:00 +0000\nMessage-ID: <1@example.com>\n\nHello there\n",
            encoding="utf-8")
        out = self.tmp / "p.json"
        self.assertEqual(cli.main(["--path", str(self.data), "--out", str(out), "--workers", "2"]), 0)
        rows = {r["source"]: r for r in json.loads(out.read_text(encoding="utf-8"))["metadata"]["rows"]}
        self.assertEqual((rows["mail.eml"]["emails"], rows["mail.eml"]["metadata_errors"]), (1, 0))

    def test_complete_only_when_every_export_reports_no_gaps(self):
        a = Facts()
        a.unique("jira", "task", "1")
        a.reported("jira", "complete")
        self.assertEqual(a.status(), "complete")
        b = Facts()
        b.unique("mattermost", "message", "m")
        b.reported("mattermost", "unchecked")
        a.merge(b)
        self.assertIsNone(a.status())
        c = Facts()
        c.unique("slack", "message", "x")
        d = Facts()
        d.reported("jira", "complete")
        c.merge(d)
        self.assertIsNone(c.status())  # slack has no exporter report
        c.gap("unavailable: x")
        self.assertEqual(c.status(), "partial")


if __name__ == "__main__":
    unittest.main()
