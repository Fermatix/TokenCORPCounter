import csv
import io
import json
import tempfile
import unittest
import warnings
import zipfile
from email.message import EmailMessage
from pathlib import Path
from unittest import mock

from openpyxl import Workbook, load_workbook

from token_counter.core import Options, Source
from token_counter.report import mark_duplicates, summarize, write_report
from token_counter.scanner import scan
from token_counter.tokens import count_text


def scan_bytes(name, data):
    return scan(Source(name, Path(name).name, len(data), data=data), Options())


class CleanContentTest(unittest.TestCase):
    def test_jsonl_keeps_messages_and_business_values_but_not_service_branches(self):
        records = [
            {"id": 987, "metadata": {"text": "HIDDEN"}, "author": {"name": "TECHNICAL"},
             "source": {"body": "<p>Привет, мир!</p>"}, "custom_fields_values": [{"field_id": 42, "value": "CRM fact"}]},
            {"text": "Another message", "updated_at": 999, "amount": 125},
        ]
        text = "\n".join(json.dumps(record, ensure_ascii=False) for record in records) + "\n"
        [row] = scan_bytes("export.jsonl", text.encode())
        expected = "Привет, мир!\nCRM fact\nAnother message\n125\n"
        self.assertEqual(row.text_tokens, count_text(text))
        self.assertEqual(row.clean_text_tokens, count_text(expected))
        self.assertEqual(row.clean_chars, len(expected))
        self.assertTrue(row.clean_counted)

    def test_slack_blocks_do_not_repeat_the_plain_message(self):
        value = {"text": "Hello team", "ts": "123.456", "blocks": [{"text": "Hello team"}]}
        [row] = scan_bytes("slack/export/messages.json", json.dumps([value]).encode())
        self.assertEqual(row.clean_text_tokens, count_text("Hello team\n"))

    def test_slack_blocks_only_message_is_retained(self):
        value = {"blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "Block content"}}], "text": ""}
        [row] = scan_bytes("slack/export/messages.jsonl", json.dumps(value).encode())
        self.assertEqual(row.clean_text_tokens, count_text("Block content\n"))

    def test_url_in_a_message_is_content_while_api_url_field_is_service(self):
        value = {"url": "https://api.example.test/1", "text": "https://example.test Please review"}
        [row] = scan_bytes("message.json", json.dumps(value).encode())
        self.assertEqual(row.clean_text_tokens, count_text(value["text"] + "\n"))

    def test_utf16_json_is_transcoded_for_the_streaming_parser(self):
        raw = json.dumps({"id": 1, "text": "Привет"}, ensure_ascii=False).encode("utf-16")
        [row] = scan_bytes("message.json", raw)
        self.assertTrue(row.clean_counted)
        self.assertEqual(row.clean_text_tokens, count_text("Привет\n"))

    def test_xml_drops_attributes_and_service_branches(self):
        raw = b'<root id="42"><metadata><text>HIDDEN</text></metadata><body>Hello</body></root>'
        [row] = scan_bytes("content.xml", raw)
        self.assertEqual(row.clean_text_tokens, count_text("Hello\n"))

    def test_semicolon_csv_is_detected(self):
        [row] = scan_bytes("data.csv", b'id;description;amount\n1;A purchase;125\n')
        self.assertEqual(row.clean_text_tokens, count_text("description amount\nA purchase 125\n"))

    def test_malformed_json_retains_full_count_and_reports_missing_clean_count(self):
        raw = b'{"text":"Good",broken}'
        [row] = scan_bytes("broken.json", raw)
        self.assertEqual(row.text_tokens, count_text(raw.decode()))
        self.assertEqual(row.clean_text_tokens, 0)
        self.assertFalse(row.clean_counted)
        self.assertTrue(row.counted)
        self.assertFalse(row.error)
        self.assertIn("clean text not parsed", row.note)

    def test_markdown_removes_export_metadata_but_keeps_code_and_link_text(self):
        text = "---\nid: metadata\n---\n# Title\n- **Notion:** https://example.test\n\n[Readable](url) text\n```py\nid = 123\n```\n"
        [row] = scan_bytes("page.md", text.encode())
        self.assertEqual(row.clean_text_tokens, count_text("Title\nReadable text\nid = 123\n"))
        self.assertEqual(row.text_tokens, count_text(text))

    def test_csv_drops_identifier_columns_and_preserves_quoted_business_values(self):
        text = 'id,description,amount,created_at\n1,"A, B",125,2026-01-01\n'
        [row] = scan_bytes("data.csv", text.encode())
        self.assertEqual(row.clean_text_tokens, count_text("description amount\nA, B 125\n"))
        self.assertEqual(row.text_tokens, count_text(text))


class SpreadsheetRecoveryTest(unittest.TestCase):
    def test_xlsx_keeps_invalid_date_number_and_counts_only_actual_rows(self):
        book = Workbook()
        sheet = book.active
        sheet.title = "Data"
        sheet.append(["id", "description", "amount"])
        sheet.append([123, "A purchase", 15654228])
        sheet["C2"].number_format = "yyyy-mm-dd"
        stream = io.BytesIO()
        book.save(stream)
        with warnings.catch_warnings(record=True) as emitted:
            [row] = scan_bytes("data.xlsx", stream.getvalue())
        self.assertTrue(row.counted)
        self.assertFalse(row.error)
        self.assertEqual(emitted, [])
        self.assertIn("invalid Excel dates kept as raw numbers: 1", row.note)
        self.assertEqual(row.clean_text_tokens, count_text("Data\ndescription amount\nA purchase 15654228\n"))

    def test_xls_retries_sector_overlap_and_marks_the_recovery(self):
        import xlrd

        sheet = mock.Mock(name="sheet")
        sheet.name, sheet.nrows = "Data", 2
        sheet.row_values.side_effect = [["description"], ["Recovered content"]]
        book = mock.Mock()
        book.sheets.return_value = [sheet]
        with mock.patch("xlrd.open_workbook", side_effect=[xlrd.compdoc.CompDocError("overlap"), book]) as opener:
            # Give detect() an OLE signature and .xls extension.
            raw = bytes.fromhex("d0cf11e0a1b11ae1") + bytes(512)
            [row] = scan_bytes("report.xls", raw)
        self.assertTrue(row.counted)
        self.assertGreater(row.clean_text_tokens, 0)
        self.assertTrue(opener.call_args.kwargs["ignore_workbook_corruption"])
        self.assertIn("OLE sector overlap", row.note)


class AttachmentTotalsTest(unittest.TestCase):
    def test_email_uses_one_body_representation_and_separates_attachments(self):
        message = EmailMessage()
        message['Subject'] = 'Service header'
        message.set_content('Message body')
        message.add_alternative('<p>Message body</p>', subtype='html')
        message.add_attachment(b'Attachment text', maintype='text', subtype='plain', filename='note.txt')
        rows = scan_bytes('source/mail.eml', message.as_bytes())
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].clean_text_tokens, count_text('Message body\n'))
        self.assertFalse(rows[0].is_attachment)
        self.assertTrue(rows[1].is_attachment)
        self.assertEqual(rows[1].attachment_tokens, count_text('Attachment text'))

    def test_read_errors_clean_errors_and_unsupported_files_are_separate(self):
        rows = scan_bytes('source/bad.json', b'{bad}')
        rows += scan_bytes('source/bad.pdf', b'%PDF-1.4\ngarbage')
        rows += scan_bytes('source/talk.mp3', b'ID3\x04\x00\x00')
        _, total = summarize(rows, 'source')
        self.assertEqual(total['errors'], 1)
        self.assertEqual(total['clean_errors'], 1)
        self.assertEqual(total['not_counted'], 2)

    def test_nested_archives_inherit_attachment_status_without_double_counting(self):
        nested = io.BytesIO()
        with zipfile.ZipFile(nested, "w") as archive:
            archive.writestr("note.txt", "Attachment content")
        outer = io.BytesIO()
        with zipfile.ZipFile(outer, "w") as archive:
            archive.writestr("messages.json", '{"id":123,"text":"Main content"}')
            archive.writestr("attachments/inner.zip", nested.getvalue())
        rows = scan_bytes("source/export.zip", outer.getvalue())
        mark_duplicates(rows)
        _, total = summarize(rows, "source")
        main, attachment = rows
        self.assertFalse(main.is_attachment)
        self.assertTrue(attachment.is_attachment)
        self.assertEqual(total["clean_tokens"], main.clean_text_tokens)
        self.assertEqual(total["dirty_tokens"], main.text_tokens)
        self.assertEqual(total["attachment_tokens"], attachment.text_tokens)
        self.assertEqual(total["dirty_with_attachments"], sum(row.total_tokens for row in rows))
        self.assertEqual(total["clean_with_attachments"], sum(row.clean_text_tokens for row in rows))
        self.assertEqual(total["clean_with_attachments"], total["clean_tokens"] +
                         total["clean_attachment_text_tokens"] + total["image_tokens"])

    def test_exact_duplicates_are_excluded_from_clean_totals_but_remain_in_full_totals(self):
        rows = scan_bytes("source/one.txt", b"Repeated content") + scan_bytes("source/two.txt", b"Repeated content")
        rows += scan_bytes("source/attachments/a.txt", b"Attached copy")
        rows += scan_bytes("source/attachments/b.txt", b"Attached copy")
        mark_duplicates(rows)
        _, total = summarize(rows, "source")
        main, attachment = rows[0], rows[2]
        self.assertEqual(rows[1].duplicate_of, main.path)
        self.assertEqual(rows[3].duplicate_of, attachment.path)
        self.assertEqual(total["duplicate_files"], 2)
        self.assertEqual(total["dirty_tokens"], 2 * main.text_tokens)
        self.assertEqual(total["attachment_text_tokens"], 2 * attachment.text_tokens)
        self.assertEqual(total["dirty_with_attachments"], 2 * (main.text_tokens + attachment.text_tokens))
        self.assertEqual(total["clean_tokens"], main.clean_text_tokens)
        self.assertEqual(total["clean_attachment_text_tokens"], attachment.clean_text_tokens)
        self.assertEqual(total["clean_with_attachments"], main.clean_text_tokens + attachment.clean_text_tokens)
        self.assertEqual(total["unique_clean_with_attachments"], total["clean_with_attachments"])

    def test_json_csv_and_xlsx_expose_the_same_totals_and_column_definitions(self):
        rows = scan_bytes("source/main.json", b'{"id":1,"text":"Content"}')
        rows += scan_bytes("source/attachments/note.txt", b"Attachment")
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            for suffix in ("json", "csv", "xlsx", "md"):
                write_report(rows, directory / ("report." + suffix), with_base64=False)
            payload = json.loads((directory / "report.json").read_text())
            with (directory / "report.csv").open(encoding="utf-8-sig", newline="") as stream:
                records = list(csv.DictReader(stream))
            book = load_workbook(directory / "report.xlsx", read_only=True, data_only=True)
            try:
                sheet = book["sources"]
                values = sheet.iter_rows(values_only=True)
                headers = next(values)
                totals = dict(zip(headers, list(values)[-1]))
            finally:
                book.close()
            for column in ("clean_tokens", "dirty_tokens", "attachment_tokens", "clean_with_attachments",
                           "dirty_with_attachments", "unique_clean_with_attachments"):
                self.assertEqual(payload["total"][column], totals[column])
                self.assertEqual(int(records[-1][column]), totals[column])
                self.assertIn(column, payload["definitions"])


if __name__ == "__main__":
    unittest.main()
