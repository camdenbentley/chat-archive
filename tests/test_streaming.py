import io
import json
import tracemalloc
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from test_chat_archive import Base, CLAUDE, GPT
from chat_archive import loader
from chat_archive.loader import load
from chat_archive.parser import ArchiveError, LoadOptions
from chat_archive.streaming import Stream


class StreamingTests(Base):
    def small_chunks(self, size=3):
        class Small(Stream):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, chunk_size=size, **kwargs)
        return mock.patch.object(loader, "Stream", Small)

    def raw(self, data, name="input.json"):
        p = self.dir / name
        p.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
        return str(p)

    def summary(self, path):
        return [c.to_dict() for c in load([path])]

    def test_small_chunks_preserve_unicode_and_content(self):
        data = self.data()
        data[0]["title"] = 'Café 🌍 日本語 "quoted" \\ slash'
        data[0]["update_time"] = 2000000000
        encoded = json.dumps(data, ensure_ascii=False).encode("utf-8-sig")
        p = self.raw(encoded)
        expected = self.summary(p)
        for size in (1, 2, 3, 7, 64):
            with self.subTest(size=size), self.small_chunks(size):
                self.assertEqual(self.summary(p), expected)

    def test_numbers_across_chunks(self):
        data = b"[12345, -12.5e-2, 1E+3, true, false, null, 0]"
        s = Stream(io.BytesIO(data), "x", 1000, 1, chunk_size=1)
        self.assertEqual(list(s.conversations()), json.loads(data))

    def test_wrapped_and_single_exports(self):
        one = self.data()[0]
        for value in (
            self.data(),
            {"metadata": {"x": [1, 2]}, "conversations": self.data(), "extra": True},
            {"conversations": self.data(), "metadata": "after"},
            one,
            {"conversations": self.data(), **one},
            {**one, "conversations": self.data()},
            {"conversations": [], "conversations": self.data()},
            [],
        ):
            with self.subTest(kind=type(value).__name__):
                p = self.save(value)
                expected = self.summary(p)
                with self.small_chunks():
                    self.assertEqual(self.summary(p), expected)

    def test_ambiguous_wrapper_rolls_back_first_interpretation(self):
        initial = load([GPT])
        other = self.data()[0]
        alternate = dict(other, title="Discarded interpretation", update_time=3000000000)
        root = {"conversations": [alternate], **other}
        p = self.save(root)
        result = {c.id: c for c in load([GPT, p])}
        self.assertEqual(result[other["id"]].title, {c.id: c for c in initial}[other["id"]].title)

    def test_zip_archive(self):
        p = self.dir / "export.zip"
        with zipfile.ZipFile(p, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("conversations-000.json", Path(GPT).read_bytes())
            z.writestr("conversations-001.json", Path(CLAUDE).read_bytes())
        with self.small_chunks(5):
            self.assertEqual(len(load([str(p)])), 3)

    def test_rejects_invalid_json(self):
        cases = [
            b"", b" ", b"[", b"{}", b"[1,]", b"[,]", b"[1 2]", b"[1]]",
            b'{"conversations":[],}', b'{"conversations":[]', b'{"conversations" []}',
            b'{1: 2}', b'null', b'"text"', b'123', b'[] trailing',
            b'[\xff]', b'[]\xff', b'[]\xe2\x82', b'\xef\xbb\xbf\xef\xbb\xbf[]',
            b'\xc2\xa0[]', b'[{"mapping":{}}', b'{"conversations": [], "conversations": 3}',
        ]
        for data in cases:
            with self.subTest(data=data), self.small_chunks(1), self.assertRaises(ArchiveError):
                load([self.raw(data)])

    def test_error_location(self):
        p = self.raw('[\n\n  invalid\n]')
        with self.small_chunks(2), self.assertRaises(ArchiveError) as ctx:
            load([p])
        self.assertIn("line 3", str(ctx.exception))

    def test_limits_apply_to_unread_trailing_data(self):
        p = self.raw(b"[]" + b" " * (1024 * 1024))
        with self.assertRaisesRegex(ArchiveError, "--max-mb"):
            load([p], LoadOptions(max_mb=1))
        p = self.raw(b"[]" + b" " * (1024 * 1024 - 2))
        self.assertEqual(load([p], LoadOptions(max_mb=1)), [])

    def test_large_individual_conversation(self):
        data = self.data()
        data[0]["title"] = "long " * 100000
        p = self.save(data)
        titles = [c.title for c in load([p])]
        self.assertIn(("long " * 100000).strip(), titles)

    def test_streams_before_reading_entire_input(self):
        records = [{"mapping": {}, "id": str(i), "padding": "x" * 1000} for i in range(100)]
        f = io.BytesIO(json.dumps(records).encode())
        s = Stream(f, "x", 10**7, 10, chunk_size=256)
        it = s.conversations()
        self.assertEqual(next(it)["id"], "0")
        self.assertLess(f.tell(), len(f.getvalue()) // 2)

    def test_memory_is_lower_than_raw_export(self):
        p = self.dir / "large.json"
        with p.open("w", encoding="utf-8") as f:
            f.write("[")
            for i in range(120):
                if i:
                    f.write(",")
                json.dump({"id": str(i), "mapping": {}, "unused": "x" * 50000}, f)
            f.write("]")
        tracemalloc.start()
        try:
            result = load([str(p)])
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(len(result), 120)
        self.assertLess(peak, p.stat().st_size)

    def test_corrupt_zip_member(self):
        p = self.dir / "bad.zip"
        with zipfile.ZipFile(p, "w", zipfile.ZIP_STORED) as z:
            z.writestr("conversations.json", '[{"mapping":{},"id":"unique-marker"}]')
        data = p.read_bytes().replace(b"unique-marker", b"broken-marker")
        p.write_bytes(data)
        with self.assertRaisesRegex(ArchiveError, "cannot read ZIP"):
            load([str(p)])
