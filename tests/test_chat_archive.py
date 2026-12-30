import contextlib
import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path

from chat_archive.cli import main
from chat_archive.export import export, filename
from chat_archive.features import filter_conversations, handoff, markdown, resolve, search, stats, terminal
from chat_archive.loader import load
from chat_archive.parser import ArchiveError, Conversation, LoadOptions, Message, fence, timestamp

ROOT = Path(__file__).resolve().parents[1]
GPT = str(ROOT / "examples/chatgpt.json")
CLAUDE = str(ROOT / "examples/claude.json")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def save(self, value, name="conversations.json"):
        p = self.dir / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        return str(p)

    def data(self, path=GPT):
        return json.loads(Path(path).read_text(encoding="utf-8"))

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(list(args))
        return code, out.getvalue(), err.getvalue()


class ParsingTests(Base):
    def test_active_branch(self):
        c = resolve(load([GPT]), "gpt-shipping")
        self.assertEqual([m.role for m in c.messages], ["user", "assistant"])
        self.assertIn("homepage", c.messages[1].text)
        self.assertEqual(c.branches, 1)

    def test_optional_branch(self):
        c = resolve(load([GPT], LoadOptions(include_branches=True)), "gpt-shipping")
        self.assertEqual([m.role for m in c.messages], ["user", "assistant", "branch", "assistant"])
        self.assertIn("alternative", c.messages[-1].text)

    def test_combined_sorted_and_deduplicated(self):
        newer = self.data()
        newer[0]["title"] = "Updated title"
        newer[0]["update_time"] += 100
        p = self.save(newer)
        result = load([p, GPT, CLAUDE])
        self.assertEqual(len(result), 3)
        self.assertEqual(result[0].provider, "claude")
        self.assertEqual(resolve(result, "gpt-shipping").title, "Updated title")

    def test_missing_current_node_fallback(self):
        data = self.data()
        data[0]["current_node"] = None
        warnings = []
        c = resolve(load([self.save(data)], warnings=warnings), "gpt-shipping")
        self.assertIn("alternative", c.messages[-1].text)
        self.assertTrue(warnings)

    def test_cycle(self):
        data = self.data()[0]
        data["mapping"]["root"]["parent"] = "n2"
        warnings = []
        c = load([self.save(data)], warnings=warnings)[0]
        self.assertLessEqual(len(c.messages), 3)
        self.assertTrue(any("cycle" in w for w in warnings))

    def test_missing_parent(self):
        data = self.data()[0]
        data["mapping"]["n1"]["parent"] = "missing"
        warnings = []
        load([self.save(data)], warnings=warnings)
        self.assertTrue(any("missing parent" in w for w in warnings))

    def test_hidden_tools_thinking_and_media(self):
        data = self.data()[0]
        source = [
            {"role": "system", "content": {"content_type": "text", "parts": ["secret system"]}},
            {"role": "user", "content": {"content_type": "multimodal_text", "parts": [
                {"content_type": "image_asset_pointer"}, {"content_type": "audio_transcription", "text": "Describe this"}
            ]}},
            {"role": "assistant", "content": {"content_type": "thoughts", "thoughts": [{"summary": "Thinking hard"}]}},
            {"role": "assistant", "recipient": "python", "content": {"content_type": "code", "language": "python", "text": "print(1)"}},
            {"role": "assistant", "metadata": {"is_visually_hidden_from_conversation": True},
             "content": {"content_type": "text", "parts": ["hidden"]}},
            {"role": "assistant", "content": {"content_type": "text", "parts": ["Done \ue200cite\ue202x\ue201"]}},
        ]
        mapping = {}
        for i, m in enumerate(source):
            mapping[str(i)] = {"parent": str(i - 1) if i else None, "message": {
                "author": {"role": m["role"]}, "content": m["content"],
                "recipient": m.get("recipient", "all"), "metadata": m.get("metadata", {}),
            }}
        data["mapping"] = mapping
        data["current_node"] = str(len(source) - 1)
        p = self.save(data)
        c = load([p])[0]
        self.assertEqual([m.text for m in c.messages], ["[Image]\n\nDescribe this", "Done"])
        c = load([p], LoadOptions(include_tools=True, include_thinking=True))[0]
        self.assertEqual([m.role for m in c.messages], ["user", "thinking", "tool", "assistant"])
        self.assertIn("print(1)", c.messages[2].text)

    def test_claude_content_and_attachments(self):
        data = self.data(CLAUDE)
        data[0]["chat_messages"][0]["attachments"] = [{"file_name": "notes.txt", "extracted_content": "attached details"}]
        data[0]["chat_messages"][1]["content"].append({"type": "tool_use", "name": "search", "input": {"q": "paper"}})
        p = self.save(data)
        c = load([p])[0]
        text = "\n".join(m.text for m in c.messages)
        self.assertEqual(text.count("Suggest recyclable packaging"), 1)
        self.assertIn("[Attachment: notes.txt]", text)
        self.assertNotIn("attached details", text)
        self.assertNotIn("Tool call", text)
        c = load([p], LoadOptions(include_tools=True, include_thinking=True, include_attachments=True))[0]
        text = "\n".join(m.text for m in c.messages)
        for expected in ["attached details", "Tool call: search", "Consider small ecommerce"]:
            self.assertIn(expected, text)

    def test_claude_fallback_text(self):
        data = self.data(CLAUDE)
        del data[0]["chat_messages"][0]["content"]
        c = load([self.save(data)])[0]
        self.assertIn("recyclable", c.messages[0].text)

    def test_claude_branches(self):
        data = self.data(CLAUDE)
        msgs = data[0]["chat_messages"]
        zero = "00000000-0000-4000-8000-000000000000"
        msgs[0]["parent_message_uuid"] = zero
        msgs[1]["parent_message_uuid"] = "c1"
        msgs.append({"uuid": "c3", "sender": "assistant", "parent_message_uuid": "c1",
                     "created_at": "2026-12-24T15:03:00Z", "text": "Regenerated answer"})
        warnings = []
        c = load([self.save(data)], warnings=warnings)[0]
        self.assertEqual([m.text for m in c.messages][-1], "Regenerated answer")
        self.assertEqual(len(c.messages), 2)
        self.assertEqual(c.branches, 1)
        self.assertEqual(warnings, [])

    def test_zip_split_and_unrelated_files(self):
        p = self.dir / "export.zip"
        data = self.data()
        with zipfile.ZipFile(p, "w") as z:
            z.writestr("nested/conversations-000.json", json.dumps(data[:1]))
            z.writestr("nested/conversations-001.json", json.dumps(data[1:]))
            z.writestr("user.json", "not json")
            z.writestr("__MACOSX/conversations.json", "not json")
            z.writestr("../../outside.txt", "ignored")
        self.assertEqual(len(load([str(p)])), 2)
        self.assertEqual(sorted(x.name for x in self.dir.iterdir()), ["export.zip"])

    def test_directory(self):
        self.save(self.data(), "a/conversations.json")
        self.save(self.data(CLAUDE), "b/conversations-001.json")
        self.save({"ignored": True}, "user.json")
        self.assertEqual(len(load([str(self.dir)])), 3)

    def test_wrapped_single_and_bom(self):
        p = self.save({"conversations": self.data()})
        self.assertEqual(len(load([p])), 2)
        p = self.dir / "single.json"
        p.write_text(json.dumps(self.data()[0]), encoding="utf-8-sig")
        self.assertEqual(len(load([str(p)])), 1)

    def test_invalid_inputs(self):
        p = self.dir / "bad.json"
        p.write_text("{", encoding="utf-8")
        paths = [str(p), str(self.dir / "missing"), self.save({"x": 1}, "x.json"),
                 self.save([1], "y.json"), self.save([{"x": 1}], "z.json")]
        z = self.dir / "empty.zip"
        with zipfile.ZipFile(z, "w") as archive:
            archive.writestr("other.txt", "")
        paths.append(str(z))
        for path in paths:
            with self.subTest(path=path), self.assertRaises(ArchiveError):
                load([path])

    def test_size_limit(self):
        p = self.save([self.data()[0]])
        Path(p).write_bytes(Path(p).read_bytes() + b" " * (1024 * 1024))
        with self.assertRaisesRegex(ArchiveError, "--max-mb"):
            load([p], LoadOptions(max_mb=1))

    def test_timestamps(self):
        self.assertEqual(timestamp(0), "1970-01-01T00:00:00Z")
        self.assertEqual(timestamp("2026-12-29T20:00:00-06:00"), "2026-12-30T02:00:00Z")
        self.assertEqual(timestamp("2026-12-29T20:00:00.123456789Z"), "2026-12-29T20:00:00Z")
        self.assertEqual(timestamp("invalid"), "")
        self.assertEqual(timestamp(None), "")


class FeatureTests(Base):
    def setUp(self):
        super().setUp()
        self.cs = load([GPT, CLAUDE])

    def test_filters(self):
        self.assertEqual(len(filter_conversations(self.cs, provider="claude")), 1)
        self.assertEqual(len(filter_conversations(self.cs, since="2026-12-21", until="2026-12-21")), 1)
        self.assertEqual(len(filter_conversations(self.cs, title="PACKAGING")), 1)
        self.cs.append(Conversation("empty", "chatgpt", "Empty"))
        self.assertEqual(len(filter_conversations(self.cs)), 3)
        self.assertEqual(len(filter_conversations(self.cs, include_empty=True)), 4)

    def test_invalid_filters(self):
        for kwargs in [{"since": "bad"}, {"since": "2026-12-29", "until": "2026-01-01"}]:
            with self.assertRaises(ArchiveError):
                filter_conversations(self.cs, **kwargs)

    def test_resolve(self):
        self.assertEqual(resolve(self.cs, "claude:claude-packaging").provider, "claude")
        self.assertEqual(resolve(self.cs, "gpt-sh").id, "gpt-shipping")
        self.assertEqual(resolve(self.cs, "practice sql").id, "gpt-sql")
        with self.assertRaisesRegex(ArchiveError, "ambiguous"):
            resolve(self.cs, "gpt-")
        with self.assertRaises(ArchiveError):
            resolve(self.cs, "missing")

    def test_search(self):
        hits = search(self.cs, "shipping")
        self.assertEqual(len(hits), 3)
        self.assertTrue(all(h.role == "user" for h in search(self.cs, "shipping", role="user")))
        self.assertEqual(len(search(self.cs, '"holiday shipping"', role="user")), 1)
        self.assertEqual(search(self.cs, '"shipping holiday"'), [])
        self.assertEqual(search(self.cs, "shipping packaging"), [])
        self.assertTrue(search(self.cs, "shipping packaging", match_any=True))
        self.assertEqual(len(search(self.cs, "shipping", limit=1)), 1)
        self.assertEqual(len(search(self.cs, "ship", role="title")), 1)

    def test_invalid_search(self):
        for q in ["", "   ", '"unclosed']:
            with self.subTest(q=q), self.assertRaises(ArchiveError):
                search(self.cs, q)

    def test_markdown_metadata(self):
        c = self.cs[0]
        c.title = 'Title: "quoted"\nnext line'
        md = markdown(c)
        front = md.split("---")[1]
        self.assertIn('title: "Title: \\"quoted\\"\\nnext line"', front)
        tick = chr(96)
        fenced = fence(tick * 4, "py")
        self.assertTrue(fenced.startswith(tick * 5))

    def test_handoff_full_and_bounded(self):
        c = self.cs[0]
        full = handoff(c)
        for m in c.messages:
            self.assertIn(m.text, full)
        c.messages = [Message("user", "Opening question")] + [
            Message("assistant", f"Message {i}: " + "x" * 300) for i in range(20)
        ] + [Message("user", "Latest question")]
        for limit in [500, 700, 1000, 2000]:
            with self.subTest(limit=limit):
                result = handoff(c, limit)
                self.assertLessEqual(len(result), limit)
                self.assertIn("Opening question", result)
                self.assertIn("Latest question", result)
                self.assertIn("omitted", result)

    def test_handoff_single_long_message(self):
        c = Conversation("1", "chatgpt", "Long", messages=[Message("user", "a" * 3000)])
        result = handoff(c, 500)
        self.assertLessEqual(len(result), 500)
        with self.assertRaises(ArchiveError):
            handoff(c, 100)

    def test_stats(self):
        s = stats(self.cs)
        self.assertEqual(s["conversations"], 3)
        self.assertEqual(s["messages"], 6)
        self.assertEqual(s["providers"]["chatgpt"]["conversations"], 2)
        self.assertEqual(s["months"], {"2026-12": 3})

    def test_terminal_control_removed(self):
        self.assertEqual(terminal("a\x1b[31mb\n"), "a[31mb\n")


class ExportTests(Base):
    def setUp(self):
        super().setUp()
        self.cs = load([GPT, CLAUDE])
        self.out = self.dir / "archive"

    def test_all_formats(self):
        result = export(self.cs, str(self.out), ["markdown", "html", "jsonl"])
        self.assertEqual(result["written"], 6)
        self.assertTrue((self.out / "index.md").exists())
        self.assertEqual(len((self.out / "conversations.jsonl").read_text().splitlines()), 3)
        self.assertIn("Packaging ideas", (self.out / "viewer.html").read_text())
        if os.name == "posix":
            self.assertEqual((self.out / "viewer.html").stat().st_mode & 0o777, 0o600)

    def test_incremental_update(self):
        export(self.cs, str(self.out))
        self.assertEqual(export(self.cs, str(self.out))["written"], 0)
        self.cs[0].messages.append(Message("user", "Another message"))
        result = export(self.cs, str(self.out))
        self.assertEqual(result["written"], 1)
        self.assertIn("Another message", (self.out / filename(self.cs[0])).read_text())

    def test_modified_file_protection(self):
        export(self.cs, str(self.out))
        p = self.out / filename(self.cs[0])
        p.write_text("My edits")
        with self.assertRaisesRegex(ArchiveError, "refusing"):
            export(self.cs, str(self.out))
        self.assertEqual(p.read_text(), "My edits")
        export(self.cs, str(self.out), force=True)
        self.assertNotEqual(p.read_text(), "My edits")

    def test_unrelated_file_protection(self):
        self.out.mkdir()
        (self.out / "index.md").write_text("Original")
        with self.assertRaises(ArchiveError):
            export(self.cs, str(self.out))
        self.assertEqual((self.out / "index.md").read_text(), "Original")

    def test_prune_preserves_unmanaged(self):
        export(self.cs, str(self.out))
        (self.out / "personal.txt").write_text("Keep")
        result = export(self.cs[:1], str(self.out))
        self.assertEqual(result["retained"], 2)
        result = export(self.cs[:1], str(self.out), prune=True)
        self.assertEqual(result["deleted"], 2)
        self.assertEqual(len(list((self.out / "conversations").iterdir())), 1)
        self.assertTrue((self.out / "personal.txt").exists())

    def test_dry_run(self):
        result = export(self.cs, str(self.out), dry_run=True)
        self.assertEqual(result["written"], 4)
        self.assertFalse(self.out.exists())

    def test_safe_names_and_html(self):
        c = self.cs[0]
        c.title = "../../<script>alert(1)</script>"
        c.messages[0].text = "<script>bad()</script>"
        name = filename(c)
        self.assertEqual(len(Path(name).parts), 2)
        self.assertNotIn("..", name)
        other = Conversation("different", c.provider, c.title, c.created)
        self.assertNotEqual(name, filename(other))
        export([c], str(self.out), ["html"])
        view = (self.out / "viewer.html").read_text()
        self.assertNotIn("<script>bad()", view)
        self.assertIn("&lt;script&gt;", view)

    def test_manifest_traversal(self):
        self.out.mkdir()
        (self.out / ".chat-archive.json").write_text(json.dumps({"version": 1, "files": {"../victim": "x"}}))
        with self.assertRaises(ArchiveError):
            export(self.cs, str(self.out), prune=True, force=True)

    @unittest.skipUnless(hasattr(os, "symlink"), "symbolic links unsupported")
    def test_symlink_protection(self):
        self.out.mkdir()
        elsewhere = self.dir / "elsewhere"
        elsewhere.mkdir()
        (self.out / "conversations").symlink_to(elsewhere, target_is_directory=True)
        with self.assertRaisesRegex(ArchiveError, "symbolic link"):
            export(self.cs, str(self.out))
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_input_protection(self):
        self.out.mkdir()
        p = self.save(self.data(), "archive/conversations.jsonl")
        with self.assertRaisesRegex(ArchiveError, "input file"):
            export(self.cs, str(self.out), ["jsonl"], force=True, inputs=[p])


class CLITests(Base):
    def test_commands(self):
        for args in [
            ["list", GPT, CLAUDE],
            ["search", "shipping", GPT, CLAUDE],
            ["show", "gpt-shipping", GPT],
            ["handoff", "claude-packaging", CLAUDE],
            ["stats", GPT, CLAUDE],
        ]:
            with self.subTest(args=args):
                code, out, err = self.cli(*args)
                self.assertEqual(code, 0, err)
                self.assertTrue(out.strip())

    def test_json_commands(self):
        for args in [["list", GPT], ["search", "sqlite", GPT], ["show", "gpt-sql", GPT], ["stats", GPT]]:
            code, out, err = self.cli(*args, "--json")
            self.assertEqual(code, 0, err)
            json.loads(out)

    def test_handoff_output(self):
        out = str(self.dir / "handoff.md")
        self.assertEqual(self.cli("handoff", "gpt-sql", GPT, "-o", out)[0], 0)
        self.assertEqual(self.cli("handoff", "gpt-sql", GPT, "-o", out)[0], 2)
        self.assertEqual(self.cli("handoff", "gpt-sql", GPT, "-o", out, "--force")[0], 0)
        self.assertEqual(self.cli("handoff", "gpt-sql", GPT, "-o", GPT, "--force")[0], 2)

    def test_export_and_error(self):
        code, out, err = self.cli("export", GPT, "-o", str(self.dir / "out"), "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertIn("Dry run", out)
        code, _, err = self.cli("list", str(self.dir / "missing"))
        self.assertEqual(code, 2)
        self.assertIn("error", err)


if __name__ == "__main__":
    unittest.main()
