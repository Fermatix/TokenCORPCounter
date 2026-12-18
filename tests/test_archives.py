"""Archive regressions use generated fixtures only; analysis must work without network access."""

import bz2
import gzip
import importlib.util
import io
import lzma
import socket
import stat
import struct
import sys
import tarfile
import tempfile
import types
import unittest
import zipfile
import zlib
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from token_counter import containers, scanner, tokens  # noqa: E402
from token_counter.core import Options, Source  # noqa: E402
from token_counter.report import summarize  # noqa: E402


def source(name, data, **kwargs):
    return Source(name, name, len(data), data=data, **kwargs)


def zip_bytes(members):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for name, data in members:
            archive.writestr(name, data)
    return output.getvalue()


def tar_bytes(members):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as archive:
        for name, data in members:
            info = tarfile.TarInfo(name)
            if data is None:
                info.type = tarfile.DIRTYPE
                archive.addfile(info)
            else:
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
    return output.getvalue()


def corrupt_zip_member(raw, name):
    data = bytearray(raw)
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        offset = archive.getinfo(name).header_offset
    name_size, extra_size = struct.unpack_from("<HH", raw, offset + 26)
    data[offset + 30 + name_size + extra_size] ^= 0x01
    return bytes(data)


def encrypted_zip_member(raw, name):
    # Mark an entry encrypted without a password fixture: the scanner must never attempt to read it.
    data = bytearray(raw)
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        info = archive.getinfo(name)
        struct.pack_into("<H", data, info.header_offset + 6, info.flag_bits | 1)
        position = archive.start_dir
        for member in archive.infolist():
            if member.filename == name:
                flags = struct.unpack_from("<H", data, position + 8)[0]
                struct.pack_into("<H", data, position + 8, flags | 1)
                break
            lengths = struct.unpack_from("<HHH", data, position + 28)
            position += 46 + sum(lengths)
    return bytes(data)


def rar_stored(members, *, compressed=(), corrupt=()):
    """Small RAR4 stored entries, generated locally (no proprietary writer or downloaded fixture)."""
    def header(kind, flags, body):
        raw = struct.pack("<BHH", kind, flags, len(body) + 7) + body
        return struct.pack("<H", zlib.crc32(raw) & 0xFFFF) + raw

    chunks = [b"Rar!\x1a\x07\x00", header(0x73, 0, bytes(6))]
    for name, data in members:
        encoded_name = name.encode("ascii")
        date = ((2026 - 1980) << 25) | (12 << 21) | (11 << 16)
        crc = zlib.crc32(data) ^ (1 if name in corrupt else 0)
        # A non-stored method only exercises the missing-backend path; it is never decompressed.
        method = 0x31 if name in compressed else 0x30
        body = struct.pack("<IIBIIBBHI", len(data), len(data), 3, crc, date,
                           20, method, len(encoded_name), stat.S_IFREG | 0o644) + encoded_name
        chunks.extend([header(0x74, 0x8000, body), data])
    chunks.append(header(0x7B, 0, b""))
    return b"".join(chunks)


def rar_info(name, size, *, directory=False, encrypted=False, symlink=False):
    return types.SimpleNamespace(filename=name, file_size=size, is_dir=lambda: directory,
                                 is_file=lambda: not directory and not symlink,
                                 is_symlink=lambda: symlink, needs_password=lambda: encrypted)


def fake_rar(infos, contents, *, directory_error=None, encrypted=False):
    module = types.ModuleType("rarfile")
    module.RarCannotExec = type("RarCannotExec", (Exception,), {})
    archive = mock.MagicMock()
    archive.__enter__.return_value = archive
    archive.infolist.return_value = infos
    archive.strerror.return_value = directory_error
    archive.needs_password.return_value = encrypted

    def open_member(info):
        content = contents[info.filename]
        if isinstance(content, Exception):
            raise content
        return io.BytesIO(content)

    archive.open.side_effect = open_member
    module.RarFile = mock.Mock(return_value=archive)
    return module, archive


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(socket.socket, "connect", side_effect=AssertionError("analysis must stay offline")).start()

    def assert_uncounted(self, row, reason=None, *, error=False):
        self.assertFalse(row.counted)
        self.assertFalse(row.clean_counted)
        self.assertEqual(row.error, error)
        self.assertEqual((row.text_tokens, row.clean_text_tokens, row.image_tokens), (0, 0, 0))
        if reason:
            self.assertIn(reason, row.note)

    def test_zip_corruption_encryption_and_limit_keep_successful_members(self):
        raw = zip_bytes([("first.txt", b"first"), ("damaged.txt", b"damaged"), ("locked.txt", b"locked"),
                         ("large.txt", b"x" * 101), ("last.txt", b"last")])
        raw = encrypted_zip_member(corrupt_zip_member(raw, "damaged.txt"), "locked.txt")
        rows = scanner.scan(source("files.zip", raw), Options(max_member_bytes=100))
        by = {row.path.removeprefix("files.zip!/"): row for row in rows}
        self.assertEqual(set(by), {"first.txt", "damaged.txt", "locked.txt", "large.txt", "last.txt"})
        self.assertEqual(by["first.txt"].text_tokens, tokens.count_text("first"))
        self.assertEqual(by["last.txt"].text_tokens, tokens.count_text("last"))
        self.assert_uncounted(by["damaged.txt"], "CRC", error=True)
        self.assert_uncounted(by["locked.txt"], "encrypted")
        self.assert_uncounted(by["large.txt"], "--max-member-mb")

    def test_zip_corrupt_or_encrypted_mimetype_does_not_hide_other_files(self):
        original = zip_bytes([("mimetype", b"application/octet-stream"), ("dir/ok.txt", b"hello")])
        for raw in (corrupt_zip_member(original, "mimetype"), encrypted_zip_member(original, "mimetype")):
            with self.subTest(raw=raw[-12:]):
                rows = scanner.scan(source("data.zip", raw), Options())
                self.assertEqual([row.path for row in rows], ["data.zip!/mimetype", "data.zip!/dir/ok.txt"])
                self.assertFalse(rows[0].counted)
                self.assertEqual(rows[1].text_tokens, tokens.count_text("hello"))

    def test_zip_handler_exception_and_spilled_crc_error_are_isolated(self):
        raw = zip_bytes([("first.txt", b"first"), ("bad.txt", b"bad"), ("last.txt", b"last")])

        def scan_child(src, opts):
            if src.name == "bad.txt":
                raise ValueError("handler failed")
            return scanner.scan(src, opts)

        rows = containers.scan_zip(source("data.zip", raw), Options(), scan_child)
        self.assertEqual(len(rows), 3)
        self.assert_uncounted(rows[1], "handler failed", error=True)
        with mock.patch.object(containers, "SPILL_BYTES", 1):
            rows = scanner.scan(source("data.zip", corrupt_zip_member(raw, "bad.txt")), Options())
        self.assertEqual(len(rows), 3)
        self.assert_uncounted(rows[1], "CRC", error=True)
        self.assertTrue(rows[0].counted and rows[2].counted)

    def test_large_zip_member_is_not_opened(self):
        raw = zip_bytes([("oversized.txt", b"x" * 17), ("ok.txt", b"ok")])
        opened = []
        original = zipfile.ZipFile.open

        def audited(archive, member, *args, **kwargs):
            opened.append(member.filename if isinstance(member, zipfile.ZipInfo) else member)
            return original(archive, member, *args, **kwargs)

        with mock.patch.object(zipfile.ZipFile, "open", audited):
            rows = scanner.scan(source("data.zip", raw), Options(max_member_bytes=16))
        self.assertNotIn("oversized.txt", opened)
        self.assert_uncounted(rows[0], "--max-member-mb")
        self.assertTrue(rows[1].counted)

    def test_tar_individual_extraction_failure_preserves_next_member(self):
        raw = tar_bytes([("dir/", None), ("first.txt", b"first"), ("bad.txt", b"bad"), ("last.txt", b"last")])
        original = tarfile.TarFile.extractfile

        def read_member(archive, member):
            if member.name == "bad.txt":
                raise tarfile.ReadError("damaged member")
            return original(archive, member)

        with mock.patch.object(tarfile.TarFile, "extractfile", read_member):
            rows = scanner.scan(source("data.tar", raw), Options())
        self.assertEqual([r.path for r in rows], [f"data.tar!/{name}" for name in ("first.txt", "bad.txt", "last.txt")])
        self.assert_uncounted(rows[1], "damaged member", error=True)
        self.assertTrue(rows[0].counted and rows[2].counted)

    def test_tar_truncated_member_keeps_previous_success(self):
        raw = tar_bytes([("first.txt", b"first"), ("truncated.txt", b"x" * 2000)])[:1540]
        rows = scanner.scan(source("broken.tar", raw), Options())
        by = {row.path: row for row in rows}
        self.assertEqual(by["broken.tar!/first.txt"].text_tokens, tokens.count_text("first"))
        self.assert_uncounted(by["broken.tar!/truncated.txt"], error=True)
        self.assertEqual(sum(row.text_tokens for row in rows), tokens.count_text("first"))

    def test_tar_bad_directory_tail_keeps_already_counted_members(self):
        raw = tar_bytes([("first.txt", b"first")])
        original = tarfile.TarFile.__iter__

        def failing_iterator(archive):
            yield next(original(archive))
            raise tarfile.ReadError("damaged directory tail")

        with mock.patch.object(tarfile.TarFile, "__iter__", failing_iterator):
            rows = scanner.scan(source("broken.tar", raw), Options())
        self.assertEqual([r.path for r in rows], ["broken.tar!/first.txt", "broken.tar"])
        self.assertTrue(rows[0].counted)
        self.assert_uncounted(rows[1], "directory tail", error=True)

    def test_tar_large_members_are_skipped_before_opening(self):
        raw = tar_bytes([("big.txt", b"x" * 17), ("ok.txt", b"ok")])
        original = tarfile.TarFile.extractfile
        opened = []

        def read_member(archive, member):
            opened.append(member.name)
            return original(archive, member)

        with mock.patch.object(tarfile.TarFile, "extractfile", read_member):
            rows = scanner.scan(source("data.tar", raw), Options(max_member_bytes=16))
        self.assertEqual(opened, ["ok.txt"])
        self.assert_uncounted(rows[0], "--max-member-mb")

    def test_tar_and_zip_spill_large_members_and_remove_temporary_files(self):
        for kind, raw, handler in (("zip", zip_bytes([("deep/data.txt", b"hello")]), containers.scan_zip),
                                    ("tar", tar_bytes([("deep/data.txt", b"hello")]), containers.scan_tar)):
            with self.subTest(kind=kind), mock.patch.object(containers, "SPILL_BYTES", 4):
                paths = []

                def scan_child(src, opts):
                    self.assertIsNone(src.data)
                    self.assertEqual(src.read(), b"hello")
                    self.assertEqual((src.depth, src.attachment), (3, True))
                    paths.append(src.file)
                    return scanner.scan(src, opts)

                rows = handler(source(f"data.{kind}", raw, depth=2, attachment=True), Options(), scan_child)
                self.assertEqual(rows[0].path, f"data.{kind}!/deep/data.txt")
                self.assertTrue(rows[0].counted and rows[0].is_attachment)
                self.assertTrue(paths)
                self.assertTrue(all(not path.exists() for path in paths))

    def test_streaming_limits_short_reads_and_declared_size_mismatch(self):
        parent = source("data.zip", b"unused")
        for declared, spill in ((None, 4), (1, 4), (10, 4), (None, 100)):
            with self.subTest(declared=declared, spill=spill), mock.patch.object(containers, "SPILL_BYTES", spill):
                stream = io.BytesIO(b"x" * 100)
                with mock.patch.object(stream, "read", wraps=stream.read) as read:
                    [row] = containers._scan_member(parent, "big.txt", declared, lambda: stream,
                                                    Options(max_member_bytes=16), scanner.scan)
                self.assert_uncounted(row, "--max-member-mb")
                self.assertTrue(stream.closed)
                self.assertTrue(all(call.args[0] <= 17 for call in read.call_args_list))
        [row] = containers._scan_member(parent, "short.txt", 10, lambda: io.BytesIO(b"short"), Options(), scanner.scan)
        self.assert_uncounted(row, "size mismatch", error=True)

        class ShortReads(io.BytesIO):
            def read(self, n=-1):
                return super().read(min(n, 2))

        [row] = containers._scan_member(parent, "short-reads.txt", 5, lambda: ShortReads(b"hello"),
                                        Options(max_member_bytes=5), scanner.scan)
        self.assertEqual(row.text_tokens, tokens.count_text("hello"))

    def test_single_compressed_files_and_compressed_tar_keep_leaf_paths(self):
        for kind, compress in (("gz", gzip.compress), ("bz2", bz2.compress), ("xz", lzma.compress)):
            with self.subTest(kind=kind):
                raw = compress(b"hello")
                [row] = scanner.scan(source(f"notes.txt.{kind}", raw), Options())
                self.assertEqual(row.path, f"notes.txt.{kind}!/notes.txt")
                self.assertEqual(row.text_tokens, tokens.count_text("hello"))
                [limited] = scanner.scan(source(f"notes.txt.{kind}", raw), Options(max_member_bytes=4))
                self.assert_uncounted(limited, "--max-member-mb")
                raw = compress(tar_bytes([("directory/", None), ("directory/notes.txt", b"hello")]))
                [row] = scanner.scan(source(f"data.tar.{kind}", raw), Options())
                self.assertEqual(row.path, f"data.tar.{kind}!/directory/notes.txt")

    def test_depth_limit_keeps_nested_archive_row_and_other_leaf_members(self):
        raw = zip_bytes([("top.txt", b"top"), ("nested.zip", zip_bytes([("hidden.txt", b"hidden")]))])
        rows = scanner.scan(source("data.zip", raw), Options(max_depth=1))
        self.assertEqual([row.path for row in rows], ["data.zip!/top.txt", "data.zip!/nested.zip"])
        self.assertTrue(rows[0].counted)
        self.assert_uncounted(rows[1], "--max-depth")
        [root] = scanner.scan(source("data.zip", raw), Options(max_depth=0))
        self.assert_uncounted(root, "--max-depth")

    def test_links_are_explicitly_skipped_and_directories_do_not_create_rows(self):
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as archive:
            archive.writestr("dir/", b"")
            link = zipfile.ZipInfo("link.txt")
            link.create_system = 3
            link.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(link, "../private.txt")
        [row] = scanner.scan(source("data.zip", output.getvalue()), Options())
        self.assert_uncounted(row, "symbolic link")
        output = io.BytesIO()
        with tarfile.open(fileobj=output, mode="w") as archive:
            link = tarfile.TarInfo("link.txt")
            link.type, link.linkname = tarfile.SYMTYPE, "../private.txt"
            archive.addfile(link)
        [row] = scanner.scan(source("data.tar", output.getvalue()), Options())
        self.assert_uncounted(row, "link")

    def test_system_metadata_has_skipped_file_rows_instead_of_disappearing(self):
        members = [("dir/.DS_Store", b"junk"), ("__MACOSX/._note.txt", b"junk"), ("dir/ok.txt", b"hello")]
        for kind, raw in (("zip", zip_bytes(members)), ("tar", tar_bytes(members))):
            with self.subTest(kind=kind):
                rows = scanner.scan(source(f"data.{kind}", raw), Options())
                self.assertEqual(len(rows), 3)
                for row in rows[:2]:
                    self.assert_uncounted(row, "system metadata")
                self.assertEqual(rows[2].text_tokens, tokens.count_text("hello"))

    def test_windows_member_paths_are_consistent_and_directories_stay_out_of_rows(self):
        raw = zip_bytes([("folder\\", b""), ("folder\\deep\\notes.txt", b"hello"), ("folder\\.DS_Store", b"junk")])
        rows = scanner.scan(source("data.zip", raw), Options())
        self.assertEqual([r.path for r in rows], ["data.zip!/folder/deep/notes.txt", "data.zip!/folder/.DS_Store"])
        self.assertEqual(rows[0].text_tokens, tokens.count_text("hello"))
        self.assert_uncounted(rows[1], "system metadata")

    def test_multilevel_archive_reports_every_leaf_without_double_counting(self):
        inner = zip_bytes([("deep/ok.txt", b"deep text"), ("deep/bad.txt", b"damaged"),
                           ("deep/locked.txt", b"encrypted"), ("deep/empty.txt", b"")])
        inner = encrypted_zip_member(corrupt_zip_member(inner, "deep/bad.txt"), "deep/locked.txt")
        middle = tar_bytes([("folder/", None), ("folder/notes.txt", b"middle text"), ("folder/inner.zip", inner),
                            ("folder/large.txt", b"x" * 2049)])
        outer = zip_bytes([("dir/", b""), ("dir/top.txt", b"top text"), ("dir/middle.tar.gz", gzip.compress(middle))])
        rows = scanner.scan(source("outer.zip", outer), Options(max_member_bytes=2048, base64=True))
        prefix = "outer.zip!/dir/middle.tar.gz!/folder/"
        expected = {
            "outer.zip!/dir/top.txt": "top text",
            prefix + "notes.txt": "middle text",
            prefix + "inner.zip!/deep/ok.txt": "deep text",
            prefix + "inner.zip!/deep/empty.txt": "",
        }
        skipped = {prefix + "large.txt", prefix + "inner.zip!/deep/bad.txt", prefix + "inner.zip!/deep/locked.txt"}
        self.assertEqual({row.path for row in rows}, set(expected) | skipped)
        self.assertEqual(len(rows), len(expected) + len(skipped))
        by = {row.path: row for row in rows}
        for path, text in expected.items():
            self.assertEqual(by[path].text_tokens, tokens.count_text(text))
            self.assertTrue(by[path].counted)
            self.assertEqual(by[path].fmt, "txt")
        self.assert_uncounted(by[prefix + "large.txt"], "--max-member-mb")
        self.assert_uncounted(by[prefix + "inner.zip!/deep/bad.txt"], "CRC", error=True)
        self.assert_uncounted(by[prefix + "inner.zip!/deep/locked.txt"], "encrypted")
        summary, totals = summarize(rows, "source")
        self.assertEqual(len(summary), 1)
        self.assertEqual(totals["files"], 7)
        self.assertEqual((totals["not_counted"], totals["errors"]), (3, 1))
        expected_tokens = sum(tokens.count_text(text) for text in expected.values())
        self.assertEqual(totals["total_tokens"], expected_tokens)
        self.assertEqual(totals["dirty_with_attachments"], expected_tokens)
        self.assertEqual(totals["clean_with_attachments"], expected_tokens)

    def test_rar_backend_failure_encryption_limit_and_corruption_are_per_file(self):
        infos = [rar_info("folder/", 0, directory=True), rar_info("first.txt", 5), rar_info("bad.txt", 3),
                 rar_info("locked.txt", 6, encrypted=True), rar_info("large.txt", 101), rar_info("last.txt", 4)]
        module, archive = fake_rar(infos, {"first.txt": b"first", "bad.txt": ValueError("CRC failed"), "last.txt": b"last"})
        with mock.patch.dict(sys.modules, rarfile=module):
            rows = scanner.scan(source("data.rar", b"Rar!\x1a\x07\x00fixture"), Options(max_member_bytes=100))
        self.assertEqual([row.path for row in rows], [f"data.rar!/{i.filename}" for i in infos[1:]])
        self.assert_uncounted(rows[1], "CRC", error=True)
        self.assert_uncounted(rows[2], "encrypted")
        self.assert_uncounted(rows[3], "--max-member-mb")
        self.assertTrue(rows[0].counted and rows[-1].counted)
        self.assertEqual([call.args[0].filename for call in archive.open.call_args_list], ["first.txt", "bad.txt", "last.txt"])

        module, archive = fake_rar(infos, {})
        archive.open.side_effect = module.RarCannotExec("Cannot find working tool")
        with mock.patch.dict(sys.modules, rarfile=module):
            rows = scanner.scan(source("data.rar", b"Rar!\x1a\x07\x00fixture"), Options(max_member_bytes=100))
        self.assertEqual(len(rows), 5)
        for row in (rows[0], rows[1], rows[4]):
            self.assert_uncounted(row, "backend unavailable", error=True)
        self.assertTrue(all(row.total_tokens == 0 for row in rows))

    def test_nested_rar_stays_a_container_and_inherits_attachment_role(self):
        module, archive = fake_rar([rar_info("inside/deep.txt", 5)], {"inside/deep.txt": b"hello"})
        raw = zip_bytes([("attachments/data.rar", b"Rar!\x1a\x07\x00fixture")])
        with mock.patch.dict(sys.modules, rarfile=module):
            [row] = scanner.scan(source("data.zip", raw), Options())
        self.assertEqual(row.path, "data.zip!/attachments/data.rar!/inside/deep.txt")
        self.assertTrue(row.counted and row.is_attachment)
        self.assertEqual(row.attachment_text_tokens, tokens.count_text("hello"))
        self.assertEqual(row.dirty_tokens, 0)
        with mock.patch.dict(sys.modules, rarfile=module):
            [row] = scanner.scan(source("data.rar", b"Rar!\x1a\x07\x00fixture"), Options())
        self.assertFalse(row.is_attachment)
        self.assertEqual(row.dirty_tokens, tokens.count_text("hello"))

    def test_rar_partial_directory_and_unavailable_headers_are_not_empty_successes(self):
        module, _ = fake_rar([rar_info("ok.txt", 5)], {"ok.txt": b"hello"}, directory_error="broken directory")
        with mock.patch.dict(sys.modules, rarfile=module):
            rows = scanner.scan(source("data.rar", b"Rar!\x1a\x07\x00fixture"), Options())
        self.assertTrue(rows[0].counted)
        self.assert_uncounted(rows[1], "broken directory", error=True)
        module, _ = fake_rar([], {}, encrypted=True)
        with mock.patch.dict(sys.modules, rarfile=module):
            [row] = scanner.scan(source("data.rar", b"Rar!\x1a\x07\x00fixture"), Options())
        self.assert_uncounted(row, "encrypted RAR headers", error=True)

    def test_rar_missing_package_is_a_clear_uncounted_archive(self):
        with mock.patch.dict(sys.modules, rarfile=None):
            [row] = scanner.scan(source("data.rar", b"Rar!\x1a\x07\x00fixture"), Options())
        self.assertEqual(row.category, "archive")
        self.assert_uncounted(row, "missing package rarfile", error=True)

    def test_rar_disk_source_keeps_original_path_for_local_multivolume_tools(self):
        module, _ = fake_rar([rar_info("ok.txt", 5)], {"ok.txt": b"hello"})
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(sys.modules, rarfile=module):
            file = Path(tmp) / "data.rar"
            file.write_bytes(b"Rar!\x1a\x07\x00fixture")
            [row] = scanner.scan(Source.from_file(file, "data.rar"), Options())
            self.assertEqual(module.RarFile.call_args.args[0], file)
            self.assertTrue(row.counted)

    @unittest.skipUnless(importlib.util.find_spec("rarfile"), "rarfile is optional and is not installed during analysis")
    def test_real_stored_rar_needs_no_external_backend(self):
        raw = rar_stored([("folder/ok.txt", b"hello"), ("nested.zip", zip_bytes([("deep.txt", b"nested")]))])
        rows = scanner.scan(source("data.rar", raw), Options())
        self.assertEqual([row.path for row in rows], ["data.rar!/folder/ok.txt", "data.rar!/nested.zip!/deep.txt"])
        self.assertEqual([row.text_tokens for row in rows], [tokens.count_text("hello"), tokens.count_text("nested")])
        self.assertTrue(all(row.counted for row in rows))

    @unittest.skipUnless(importlib.util.find_spec("rarfile"), "rarfile is optional and is not installed during analysis")
    def test_real_rar_crc_failure_keeps_successes_before_and_after(self):
        raw = rar_stored([("first.txt", b"first"), ("damaged.txt", b"damaged"), ("last.txt", b"last")],
                         corrupt={"damaged.txt"})
        rows = scanner.scan(source("data.rar", raw), Options())
        self.assertEqual([r.path for r in rows], ["data.rar!/first.txt", "data.rar!/damaged.txt", "data.rar!/last.txt"])
        self.assert_uncounted(rows[1], "CRC", error=True)
        self.assertEqual(sum(r.text_tokens for r in rows), tokens.count_text("first") + tokens.count_text("last"))

    @unittest.skipUnless(importlib.util.find_spec("rarfile"), "rarfile is optional and is not installed during analysis")
    def test_real_rar_missing_backend_lists_each_member_and_keeps_stored_files(self):
        import rarfile

        raw = rar_stored([("first.txt", b"first"), ("packed-one.txt", b"data"), ("packed-two.txt", b"more"),
                          ("last.txt", b"last")], compressed={"packed-one.txt", "packed-two.txt"})
        with mock.patch.object(rarfile, "tool_setup", side_effect=rarfile.RarCannotExec("no local backend")):
            rows = scanner.scan(source("data.rar", raw), Options())
        self.assertEqual([r.path for r in rows], ["data.rar!/first.txt", "data.rar!/packed-one.txt",
                                                "data.rar!/packed-two.txt", "data.rar!/last.txt"])
        for row in rows[1:3]:
            self.assert_uncounted(row, "backend unavailable", error=True)
        self.assertEqual(sum(r.text_tokens for r in rows), tokens.count_text("first") + tokens.count_text("last"))

    def test_7z_targets_exclude_large_unsafe_encrypted_and_special_members(self):
        module = types.ModuleType("py7zr")
        module.PasswordRequired = type("PasswordRequired", (Exception,), {})
        archive = mock.MagicMock()
        archive.__enter__.return_value = archive
        archive.needs_password.return_value = False
        archive.list.return_value = [
            types.SimpleNamespace(filename="directory/", uncompressed=0, is_directory=True),
            types.SimpleNamespace(filename="large.txt", uncompressed=101, is_directory=False),
            types.SimpleNamespace(filename="bad.txt", uncompressed=3, is_directory=False),
            types.SimpleNamespace(filename="../outside.txt", uncompressed=1, is_directory=False),
            types.SimpleNamespace(filename="C:\\outside.txt", uncompressed=1, is_directory=False),
            types.SimpleNamespace(filename="link.txt", uncompressed=1, is_directory=False, is_symlink=True),
            types.SimpleNamespace(filename="nested/ok.txt", uncompressed=5, is_directory=False),
        ]

        def extract(path, targets):
            if "bad.txt" in targets:
                raise ValueError("bad compressed member")
            self.assertEqual(targets, ["nested/ok.txt"])
            file = Path(path) / "nested" / "ok.txt"
            file.parent.mkdir()
            file.write_bytes(b"hello")

        archive.extract.side_effect = extract
        module.SevenZipFile = mock.Mock(return_value=archive)
        with mock.patch.dict(sys.modules, py7zr=module):
            rows = scanner.scan(source("data.7z", b"7z\xbc\xaf\x27\x1cfixture"), Options(max_member_bytes=100))
        self.assertEqual(len(rows), 6)
        self.assert_uncounted(rows[0], "--max-member-mb")
        self.assert_uncounted(rows[1], "bad compressed member", error=True)
        for row in rows[2:4]:
            self.assert_uncounted(row, "unsafe")
        self.assert_uncounted(rows[4], "link")
        self.assertEqual(rows[-1].text_tokens, tokens.count_text("hello"))
        archive.extractall.assert_not_called()
        self.assertEqual(archive.reset.call_count, 2)
        self.assertEqual([c.kwargs["targets"] for c in archive.extract.call_args_list],
                         [["bad.txt", "nested/ok.txt"], ["bad.txt"], ["nested/ok.txt"]])
        archive.reset.reset_mock()
        archive.extract.reset_mock()
        archive.needs_password.return_value = True
        archive.extract.side_effect = module.PasswordRequired("password required")
        with mock.patch.dict(sys.modules, py7zr=module):
            rows = scanner.scan(source("data.7z", b"7z\xbc\xaf\x27\x1cfixture"), Options(max_member_bytes=100))
        self.assertTrue(all(not row.counted for row in rows))
        self.assert_uncounted(rows[-1], "encrypted")

    def test_7z_duplicate_names_do_not_extract_oversized_namesakes(self):
        module = types.ModuleType("py7zr")
        archive = mock.MagicMock()
        archive.__enter__.return_value = archive
        archive.list.return_value = [types.SimpleNamespace(filename="same.txt", uncompressed=size, is_directory=False)
                                     for size in (5, 101)]
        module.SevenZipFile = mock.Mock(return_value=archive)
        with mock.patch.dict(sys.modules, py7zr=module):
            rows = scanner.scan(source("data.7z", b"7z\xbc\xaf\x27\x1cfixture"), Options(max_member_bytes=100))
        self.assertEqual(len(rows), 2)
        self.assert_uncounted(rows[0], "duplicate archive member name")
        self.assert_uncounted(rows[1], "--max-member-mb")
        archive.extract.assert_not_called()

    def test_7z_password_failure_does_not_skip_other_readable_members(self):
        module = types.ModuleType("py7zr")
        module.PasswordRequired = type("PasswordRequired", (Exception,), {})
        archive = mock.MagicMock()
        archive.__enter__.return_value = archive
        archive.needs_password.return_value = True
        archive.list.return_value = [types.SimpleNamespace(filename=name, uncompressed=5, is_directory=False)
                                     for name in ("locked.txt", "ok.txt")]

        def extract(path, targets):
            if "locked.txt" in targets:
                raise module.PasswordRequired("password required")
            (Path(path) / "ok.txt").write_bytes(b"hello")

        archive.extract.side_effect = extract
        module.SevenZipFile = mock.Mock(return_value=archive)
        with mock.patch.dict(sys.modules, py7zr=module):
            rows = scanner.scan(source("data.7z", b"7z\xbc\xaf\x27\x1cfixture"), Options())
        self.assert_uncounted(rows[0], "encrypted")
        self.assertEqual(rows[1].text_tokens, tokens.count_text("hello"))

    def test_7z_failed_batch_never_counts_partial_files_and_retries_siblings_once(self):
        module = types.ModuleType("py7zr")
        module.PasswordRequired = type("PasswordRequired", (Exception,), {})
        archive = mock.MagicMock()
        archive.__enter__.return_value = archive
        contents = {"first.txt": b"first", "bad.txt": b"bad", "deep/last.txt": b"last"}
        archive.list.return_value = [types.SimpleNamespace(filename=name, uncompressed=len(data), is_directory=False)
                                     for name, data in contents.items()]

        def extract(path, targets):
            for name in targets:
                file = Path(path) / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(contents[name])
                if name == "bad.txt":
                    # The bad file has the expected size but its extraction did not pass CRC.
                    raise ValueError("CRC failed for bad.txt")

        archive.extract.side_effect = extract
        module.SevenZipFile = mock.Mock(return_value=archive)
        scanned, paths = [], []

        def scan_child(src, opts):
            scanned.append(src.path)
            paths.append(src.file)
            return scanner.scan(src, opts)

        with mock.patch.dict(sys.modules, py7zr=module):
            rows = containers.scan_7z(source("data.7z", b"fixture"), Options(), scan_child)
        self.assertEqual([row.path for row in rows], [f"data.7z!/{name}" for name in contents])
        self.assertEqual(scanned, ["data.7z!/first.txt", "data.7z!/deep/last.txt"])
        self.assert_uncounted(rows[1], "CRC", error=True)
        self.assertEqual(sum(row.text_tokens for row in rows), tokens.count_text("first") + tokens.count_text("last"))
        self.assertEqual([call.kwargs["targets"] for call in archive.extract.call_args_list],
                         [list(contents), *[[name] for name in contents]])
        self.assertEqual(archive.reset.call_count, 3)
        self.assertTrue(all(not path.exists() for path in paths))

    def test_7z_batch_size_and_handler_errors_preserve_other_members(self):
        module = types.ModuleType("py7zr")
        module.PasswordRequired = type("PasswordRequired", (Exception,), {})
        archive = mock.MagicMock()
        archive.__enter__.return_value = archive
        contents = {"first.txt": b"first", "short.txt": b"short", "grown.txt": b"x" * 101,
                    "handler.txt": b"bad", "last.txt": b"last"}
        sizes = {**{name: len(data) for name, data in contents.items()}, "short.txt": 10, "grown.txt": 1}
        archive.list.return_value = [types.SimpleNamespace(filename=name, uncompressed=size, is_directory=False)
                                     for name, size in sizes.items()]

        def extract(path, targets):
            for name in targets:
                (Path(path) / name).write_bytes(contents[name])

        def scan_child(src, opts):
            if src.name == "handler.txt":
                raise ValueError("handler failed")
            return scanner.scan(src, opts)

        archive.extract.side_effect = extract
        module.SevenZipFile = mock.Mock(return_value=archive)
        with mock.patch.dict(sys.modules, py7zr=module):
            rows = containers.scan_7z(source("data.7z", b"fixture"), Options(max_member_bytes=100), scan_child)
        self.assertEqual([row.path for row in rows], [f"data.7z!/{name}" for name in contents])
        self.assert_uncounted(rows[1], "size mismatch", error=True)
        self.assert_uncounted(rows[2], "--max-member-mb")
        self.assert_uncounted(rows[3], "handler failed", error=True)
        self.assertEqual(sum(row.text_tokens for row in rows), tokens.count_text("first") + tokens.count_text("last"))
        archive.extract.assert_called_once()
        archive.reset.assert_not_called()

    def test_7z_path_aliases_and_file_directory_conflicts_have_isolated_destinations(self):
        for names in (("dir/./same.txt", "dir/same.txt"), ("Case.txt", "case.txt"),
                      ("caf\u00e9.txt", "cafe\u0301.txt"), ("branch.txt", "branch.txt/leaf.txt"),
                      ("dir\\same.txt", "dir/same.txt")):
            with self.subTest(names=names):
                module = types.ModuleType("py7zr")
                module.PasswordRequired = type("PasswordRequired", (Exception,), {})
                archive = mock.MagicMock()
                archive.__enter__.return_value = archive
                archive.list.return_value = [types.SimpleNamespace(filename=name, uncompressed=5, is_directory=False)
                                             for name in names]
                contents = dict(zip(names, (b"first", b"other")))

                def extract(path, targets):
                    self.assertEqual(len(targets), 1)
                    [name] = targets
                    file = Path(path).joinpath(*name.replace("\\", "/").split("/"))
                    file.parent.mkdir(parents=True, exist_ok=True)
                    file.write_bytes(contents[name])

                scanned = []

                def scan_child(src, opts):
                    scanned.append(src.read())
                    return scanner.scan(src, opts)

                archive.extract.side_effect = extract
                module.SevenZipFile = mock.Mock(return_value=archive)
                with mock.patch.dict(sys.modules, py7zr=module):
                    rows = containers.scan_7z(source("data.7z", b"fixture"), Options(), scan_child)
                self.assertEqual(scanned, [b"first", b"other"])
                self.assertEqual(len(rows), 2)
                self.assertTrue(all(row.counted and not row.error for row in rows))
                self.assertEqual(archive.extract.call_count, 2)

    def test_7z_legacy_file_info_uses_archive_file_flags_to_exclude_links_and_specials(self):
        module = types.ModuleType("py7zr")
        module.PasswordRequired = type("PasswordRequired", (Exception,), {})
        archive = mock.MagicMock()
        archive.__enter__.return_value = archive
        names = ["link.txt", "junction.txt", "pipe.txt", "ok.txt"]
        archive.list.return_value = [types.SimpleNamespace(filename=name, uncompressed=5, is_directory=False)
                                     for name in names]
        archive.files = [types.SimpleNamespace(filename="link.txt", is_symlink=True),
                         types.SimpleNamespace(filename="junction.txt", is_junction=True),
                         types.SimpleNamespace(filename="pipe.txt", st_fmt=stat.S_IFIFO),
                         types.SimpleNamespace(filename="ok.txt", st_fmt=stat.S_IFREG)]

        def extract(path, targets):
            self.assertEqual(targets, ["ok.txt"])
            (Path(path) / "ok.txt").write_bytes(b"hello")

        archive.extract.side_effect = extract
        module.SevenZipFile = mock.Mock(return_value=archive)
        with mock.patch.dict(sys.modules, py7zr=module):
            rows = containers.scan_7z(source("data.7z", b"fixture"), Options(), scanner.scan)
        self.assertEqual([row.path for row in rows], [f"data.7z!/{name}" for name in names])
        for row in rows[:3]:
            self.assert_uncounted(row, "link or special")
        self.assertEqual(rows[-1].text_tokens, tokens.count_text("hello"))
        archive.extract.assert_called_once()
        archive.reset.assert_not_called()

    @unittest.skipUnless(importlib.util.find_spec("py7zr"), "py7zr is not installed")
    def test_real_solid_7z_extracts_and_decompresses_members_once_without_resets(self):
        import py7zr
        from py7zr.py7zr import Worker

        contents = {f"folder-{i // 16}/deep/{i}.txt": f"member {i}".encode() for i in range(128)}
        contents["empty.txt"] = b""
        output = io.BytesIO()
        with py7zr.SevenZipFile(output, "w") as archive:
            for name, data in contents.items():
                archive.writestr(data, name)
        raw = output.getvalue()
        with py7zr.SevenZipFile(io.BytesIO(raw)) as archive:
            # Solid members share one packed stream; only the first has a packed size.
            nonempty = [info for info in archive.list() if info.uncompressed]
            self.assertIsNotNone(nonempty[0].compressed)
            self.assertTrue(all(info.compressed is None for info in nonempty[1:]))
        extract_calls, decompressed, paths = [], [], []
        original_extract = py7zr.SevenZipFile.extract
        original_decompress = Worker.decompress

        def extract(archive, *args, **kwargs):
            extract_calls.append(kwargs["targets"])
            return original_extract(archive, *args, **kwargs)

        def decompress(worker, fp, folder, fq, size, *args, **kwargs):
            decompressed.append(size)
            return original_decompress(worker, fp, folder, fq, size, *args, **kwargs)

        def scan_child(src, opts):
            name = src.path.removeprefix("data.7z!/")
            self.assertEqual(src.read(), contents[name])
            self.assertEqual((src.depth, src.attachment), (3, True))
            self.assertIsNone(src.data)
            paths.append(src.file)
            return scanner.scan(src, opts)

        with mock.patch.object(py7zr.SevenZipFile, "extract", extract), \
                mock.patch.object(py7zr.SevenZipFile, "reset", side_effect=AssertionError("unexpected reset")), \
                mock.patch.object(Worker, "decompress", decompress):
            rows = containers.scan_7z(source("data.7z", raw, depth=2, attachment=True), Options(), scan_child)
        self.assertEqual(extract_calls, [list(contents)])
        self.assertEqual(decompressed, [len(data) for data in contents.values()])
        self.assertEqual([row.path for row in rows], [f"data.7z!/{name}" for name in contents])
        self.assertTrue(all(row.counted and row.is_attachment and not row.error for row in rows))
        self.assertEqual(sum(row.text_tokens for row in rows),
                         sum(tokens.count_text(data.decode()) for data in contents.values()))
        self.assertEqual(len(paths), len(contents))
        self.assertTrue(all(not path.exists() for path in paths))

    @unittest.skipUnless(importlib.util.find_spec("py7zr"), "py7zr is not installed")
    def test_real_7z_corrupt_block_preserves_siblings_before_and_after(self):
        import py7zr

        output = io.BytesIO()
        contents = {"first.txt": b"first", "bad.txt": b"damaged", "deep/last.txt": b"last"}
        for index, (name, data) in enumerate(contents.items()):
            output.seek(0)
            with py7zr.SevenZipFile(output, "w" if index == 0 else "a",
                                   filters=[{"id": py7zr.FILTER_COPY}]) as archive:
                archive.writestr(data, name)
        raw = bytearray(output.getvalue())
        with py7zr.SevenZipFile(io.BytesIO(raw)) as archive:
            packed = archive.header.main_streams.packinfo
            self.assertEqual(len(packed.packsizes), 3)
            raw[32 + packed.packpos + packed.packsizes[0]] ^= 1
        rows = scanner.scan(source("data.7z", bytes(raw)), Options())
        self.assertEqual([row.path for row in rows], [f"data.7z!/{name}" for name in contents])
        self.assert_uncounted(rows[1], "CrcError", error=True)
        self.assertTrue(rows[0].counted and rows[-1].counted)
        self.assertEqual(sum(row.text_tokens for row in rows), tokens.count_text("first") + tokens.count_text("last"))

    @unittest.skipUnless(importlib.util.find_spec("py7zr"), "py7zr is not installed")
    def test_real_7z_nested_files_and_size_limit(self):
        import py7zr

        output = io.BytesIO()
        with py7zr.SevenZipFile(output, "w") as archive:
            archive.writestr(b"first", "folder/first.txt")
            archive.writestr(b"x" * 1001, "large.txt")
            archive.writestr(zip_bytes([("deep/last.txt", b"last")]), "nested.zip")
        rows = scanner.scan(source("data.7z", output.getvalue()), Options(max_member_bytes=1000))
        self.assertEqual([r.path for r in rows], ["data.7z!/folder/first.txt", "data.7z!/large.txt",
                                                "data.7z!/nested.zip!/deep/last.txt"])
        self.assert_uncounted(rows[1], "--max-member-mb")
        self.assertEqual(sum(r.text_tokens for r in rows), tokens.count_text("first") + tokens.count_text("last"))

    @unittest.skipUnless(importlib.util.find_spec("py7zr"), "py7zr is not installed")
    def test_real_7z_encrypted_members_are_listed_without_extraction(self):
        import py7zr

        for header_encryption in (False, True):
            with self.subTest(header_encryption=header_encryption):
                output = io.BytesIO()
                with py7zr.SevenZipFile(output, "w", password="secret", header_encryption=header_encryption) as archive:
                    archive.writestr(b"secret one", "one.txt")
                    archive.writestr(b"secret two", "two.txt")
                rows = scanner.scan(source("data.7z", output.getvalue()), Options())
                self.assertTrue(all(not row.counted and not row.clean_counted for row in rows))
                if not header_encryption:
                    self.assertEqual([r.path for r in rows], ["data.7z!/one.txt", "data.7z!/two.txt"])
                    self.assertTrue(all("encrypted" in r.note for r in rows))
                else:
                    self.assertEqual([r.path for r in rows], ["data.7z"])
                    self.assertTrue(rows[0].error)

    def test_figma_capture_is_opt_in_precedes_detect_and_failure_keeps_normal_rows(self):
        module = types.ModuleType("token_counter.figma")
        module.capture = mock.Mock(side_effect=RuntimeError("staging full"))
        opts = Options()
        opts.figma = True
        events = []
        original_detect = scanner.detect

        def capture(src, opts):
            events.append(("capture", src.path))
            raise RuntimeError("staging full")

        def detect(src):
            events.append(("detect", src.path))
            return original_detect(src)

        module.capture.side_effect = capture
        raw = zip_bytes([("dir/a.txt", b"hello"), ("b.txt", b"world")])
        with mock.patch.dict(sys.modules, {"token_counter.figma": module}), mock.patch.object(scanner, "detect", detect):
            rows = scanner.scan(source("data.fig", raw), opts)
        self.assertEqual(events[:2], [("capture", "data.fig"), ("detect", "data.fig")])
        self.assertEqual([r.path for r in rows], ["data.fig!/dir/a.txt", "data.fig!/b.txt"])
        self.assertTrue(all(r.counted and not r.error for r in rows))
        self.assertIn("Figma input not captured (data.fig): staging full", rows[0].note)
        module.capture.reset_mock()
        with mock.patch.dict(sys.modules, {"token_counter.figma": module}):
            rows = scanner.scan(source("data.fig", raw), Options())
        module.capture.assert_not_called()
        self.assertTrue(all(not r.note for r in rows))


if __name__ == "__main__":
    unittest.main()
