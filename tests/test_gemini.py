import copy
import json
import zipfile
from pathlib import Path

from test_chat_archive import Base, GPT
from chat_archive.features import handoff
from chat_archive.gemini import html_to_text
from chat_archive.loader import load
from chat_archive.parser import ArchiveError, LoadOptions

ROOT = Path(__file__).resolve().parents[1]
GEMINI = str(ROOT / "examples/gemini-MyActivity.json")


class GeminiTests(Base):
    def test_groups_and_orders_conversation(self):
        c = load([GEMINI])[0]
        self.assertEqual((c.provider, c.id), ("gemini", "gemini-launch"))
        self.assertEqual(c.title, "Write an announcement for our new collection.")
        self.assertEqual([m.role for m in c.messages], ["user", "assistant", "user", "assistant"])
        self.assertIn("[Attachment: brief.pdf]", c.messages[0].text)
        self.assertIn("**excited**", c.messages[1].text)
        self.assertEqual(c.created, "2026-12-26T12:00:00Z")
        self.assertEqual(c.updated, "2026-12-26T12:02:00Z")
        self.assertEqual(c.branches, 1)

    def test_alternative_responses(self):
        c = load([GEMINI], LoadOptions(include_branches=True))[0]
        self.assertEqual([m.role for m in c.messages[-2:]], ["branch", "assistant"])
        self.assertEqual(c.messages[-1].text, "Meet the new collection this Friday.")

    def test_zip_directory_and_other_google_activity(self):
        other = [{"header": "Search", "title": "private search", "time": "2026-12-26T12:00:00Z",
                  "products": ["Search"]}]
        p = self.dir / "takeout.zip"
        with zipfile.ZipFile(p, "w") as z:
            z.writestr("Takeout/My Activity/Gemini Apps/MyActivity.json", Path(GEMINI).read_text())
            z.writestr("Takeout/My Activity/Search/MyActivity.json", json.dumps(other))
        warnings = []
        self.assertEqual([c.provider for c in load([str(p)], warnings=warnings)], ["gemini"])
        self.assertEqual(warnings, [])
        with zipfile.ZipFile(p) as z:
            z.extractall(self.dir / "extracted")
        self.assertEqual(len(load([str(self.dir / "extracted")])), 1)

        mixed = self.save(self.data(GEMINI) + other, "mixed.json")
        warnings = []
        self.assertEqual(len(load([mixed], warnings=warnings)), 1)
        self.assertIn("ignored 1", warnings[0])

    def test_overlapping_exports_merge_turns(self):
        data = self.data(GEMINI)
        newer = self.save(data[:1], "newer.json")
        older = self.save(data[1:], "older.json")
        expected = load([GEMINI])[0].to_dict()
        actual = load([newer, older, GEMINI])
        self.assertEqual(len(actual), 1)
        self.assertEqual(actual[0].to_dict(), expected)

    def test_unlinked_records_are_separate_and_stable(self):
        data = self.data(GEMINI)
        for d in data:
            d.pop("details")
        p = self.save(data)
        a = load([p])
        b = load([self.save(list(reversed(data)), "reverse.json")])
        self.assertEqual(len(a), 2)
        self.assertEqual({c.id for c in a}, {c.id for c in b})

    def test_legacy_bard_localized_and_single(self):
        raw = {
            "header": "Bard", "title": "Submitted query Hello",
            "time": "2024-01-02T03:04:05Z",
            "titleUrl": "https://bard.google.com/chat/old123",
            "safeHtmlItem": [{"html": "<p>Hi</p>"}],
        }
        c = load([self.save(raw)])[0]
        self.assertEqual(c.id, "old123")
        self.assertEqual(c.messages[0].text, "Hello")
        raw["title"] = "質問しました こんにちは"
        raw["header"] = "Gemini アプリ"
        c = load([self.save(raw)])[0]
        self.assertEqual(c.messages[0].text, "質問しました こんにちは")

    def test_fractional_timestamps_and_attachments(self):
        base = self.data(GEMINI)[1]
        first = copy.deepcopy(base)
        second = copy.deepcopy(base)
        first.update(title="Prompted First", time="2026-12-26T12:00:00.100Z")
        second.update(title="Prompted Second", time="2026-12-26T12:00:00.900Z",
                      attachedFiles=["generated.png"])
        c = load([self.save([second, first])])[0]
        self.assertTrue(c.messages[0].text.startswith("First"))
        self.assertIn("[Attachment: generated.png]", c.messages[-1].text)

    def test_canvas_and_ignored_events(self):
        records = [
            {"header": "Gemini Apps", "title": "Used Gemini Apps", "time": "2026-12-26T12:00:00Z"},
            {"header": "Gemini Apps", "title": "Created Gemini Canvas titled Notes",
             "time": "2026-12-26T12:01:00Z", "subtitles": [{"name": "Canvas content"}]},
        ]
        result = load([self.save(records)])
        self.assertEqual(len(result), 1)
        self.assertIn("Canvas content", result[0].messages[0].text)

    def test_html_to_markdown(self):
        source = (
            "<h2>Title &amp; more</h2><script>alert(1)</script>"
            "<ul><li>One</li><li>Two<ul><li>Nested</li></ul></li></ul>"
            "<ol><li>First</li></ol>"
            '<pre><code class="language-python">if x:\n    print(x)\n</code></pre>'
            '<p><a href="https://example.com/a">Link</a> '
            '<a href="javascript:alert(1)">Unsafe</a></p>'
        )
        text = html_to_text(source)
        self.assertIn("## Title & more", text)
        self.assertNotIn("alert(1)", text)
        self.assertIn("- One\n- Two", text)
        self.assertIn("  - Nested", text)
        self.assertIn("1. First", text)
        self.assertIn("if x:\n    print(x)", text)
        self.assertIn("[Link](https://example.com/a)", text)
        self.assertNotIn("javascript:", text)

    def test_cli_merge_filter_search_export_handoff(self):
        code, out, err = self.cli("list", GEMINI, GPT, "--provider", "gemini", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(json.loads(out)), 1)
        code, out, err = self.cli("search", "Friday", GEMINI)
        self.assertEqual(code, 0, err)
        self.assertIn("gemini-launch", out)
        outdir = self.dir / "archive"
        code, _, err = self.cli("export", GEMINI, "-o", str(outdir), "--format", "markdown", "html", "jsonl")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads((outdir / "conversations.jsonl").read_text())["provider"], "gemini")
        self.assertIn("from Gemini", handoff(load([GEMINI])[0], 12000))

    def test_html_only_takeout_gives_guidance(self):
        p = self.dir / "html.zip"
        with zipfile.ZipFile(p, "w") as z:
            z.writestr("Takeout/My Activity/Gemini Apps/MyActivity.html", "<html></html>")
        with self.assertRaisesRegex(ArchiveError, "JSON"):
            load([str(p)])

    def test_malformed_optional_fields(self):
        raw = {"header": "Gemini Apps", "title": "Prompted Hello", "time": "bad",
               "details": None, "safeHtmlItem": [None, {"html": 3}], "subtitles": "x"}
        c = load([self.save([raw])])[0]
        self.assertEqual(c.messages[0].text, "Hello")
        self.assertEqual(c.created, "")
