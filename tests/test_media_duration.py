import io
import struct
import tempfile
import unittest
import zipfile
from email.message import EmailMessage
from pathlib import Path

from token_counter.core import Options, Source
from token_counter.duration import media_duration
from token_counter.report import mark_duplicates, summarize
from token_counter.scanner import scan


def box(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I", 8 + len(body)) + kind + body


def mp4_moov_at_end(milliseconds: int) -> bytes:
    """ftyp, a large mdat, then moov with mvhd: the layout of camera and phone recordings."""
    mvhd = box(b"mvhd", bytes(4) + struct.pack(">IIII", 0, 0, 1000, milliseconds) + bytes(80))
    return box(b"ftyp", b"isom" + bytes(4) + b"isommp41") + box(b"mdat", bytes(200_000)) + box(b"moov", mvhd)


def mkv(seconds: float) -> bytes:
    info = b"\x2a\xd7\xb1\x83\x0f\x42\x40" + b"\x44\x89\x88" + struct.pack(">d", seconds * 1000)
    return (b"\x1a\x45\xdf\xa3\x84\x42\x82\x81\x77" + b"\x18\x53\x80\x67\x01\xff\xff\xff\xff\xff\xff\xff"
            + b"\x15\x49\xa9\x66" + bytes([0x80 | len(info)]) + info)


class MediaDurationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def scan_file(self, name: str, **options):
        return scan(Source.from_file(self.dir / name, name), Options(**options))

    def test_mp4_with_moov_at_the_end(self):
        (self.dir / "call.mp4").write_bytes(mp4_moov_at_end(120_000))
        [row] = self.scan_file("call.mp4", speech_tokens_per_minute=100)
        self.assertEqual((row.category, row.media_seconds, row.media_speech_tokens), ("media", 120.0, 200))
        # Old columns stay untouched; the estimate appears only in the speech totals.
        self.assertEqual((row.total_tokens, row.clean_with_attachments, row.dirty_with_attachments), (0, 0, 0))
        self.assertEqual((row.clean_with_attachments_speech, row.dirty_with_attachments_speech), (200, 200))

    def test_mp4_inside_zip_member(self):
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("Takeout/video.mp4", mp4_moov_at_end(90_500))
            zf.writestr("Takeout/notes.txt", "hello")
        (self.dir / "export.zip").write_bytes(archive.getvalue())
        rows = self.scan_file("export.zip", speech_tokens_per_minute=60)
        [video] = [r for r in rows if r.path.endswith("video.mp4")]
        self.assertEqual((video.media_seconds, video.media_speech_tokens), (90.5, 90))
        _, total = summarize(rows, "source", False)
        self.assertEqual(total["media_speech_tokens"], 90)
        self.assertEqual(total["dirty_with_attachments_speech"], total["dirty_with_attachments"] + 90)

    def test_identical_recordings_count_once_in_clean_speech_totals(self):
        data = mp4_moov_at_end(60_000)
        rows = [r for name in ("calls/one.mp4", "calls/two.mp4")
                for r in scan(Source(name, Path(name).name, len(data), data=data), Options(speech_tokens_per_minute=100))]
        mark_duplicates(rows)
        _, total = summarize(rows, "source", False)
        self.assertEqual(rows[1].duplicate_of, rows[0].path)
        self.assertEqual((total["clean_with_attachments_speech"], total["unique_clean_with_attachments_speech"]), (100, 100))
        self.assertEqual(total["dirty_with_attachments_speech"], 200)

    def test_mp4_attachment_in_mbox(self):
        msg = EmailMessage()
        msg["Subject"] = "recording"
        msg.set_content("see attached")
        msg.add_attachment(mp4_moov_at_end(60_000), maintype="video", subtype="mp4", filename="rec.mp4")
        (self.dir / "mail.mbox").write_bytes(b"From a@b Mon Jan 1 00:00:00 2024\n" + msg.as_bytes() + b"\n")
        rows = self.scan_file("mail.mbox", speech_tokens_per_minute=180)
        [video] = [r for r in rows if r.path.endswith("rec.mp4")]
        self.assertEqual((video.media_seconds, video.media_speech_tokens, video.is_attachment), (60.0, 180, True))
        self.assertEqual(video.note, "")

    def test_matroska_duration(self):
        self.assertEqual(media_duration(Source("v.webm", "v.webm", 0, data=mkv(42.0))), (42.0, "matroska"))

    def test_unreadable_media_is_estimated_from_size(self):
        (self.dir / "broken.mp4").write_bytes(b"\x00\x00\x00\x18ftypisom" + bytes(1_300_000 - 16))
        [row] = self.scan_file("broken.mp4")
        self.assertEqual((row.media_seconds, row.media_speech_tokens), (2.0, 6))
        self.assertIn("estimated from size", row.method)

    def test_speech_can_be_disabled(self):
        (self.dir / "call.mp4").write_bytes(mp4_moov_at_end(120_000))
        [row] = self.scan_file("call.mp4", speech=False)
        self.assertEqual((row.media_seconds, row.media_speech_tokens), (0, 0))
        self.assertIn("needs transcription", row.note)


if __name__ == "__main__":
    unittest.main()
