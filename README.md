# chat-archive

Turn your ChatGPT, Claude and Gemini data exports into one private, searchable archive. Read the original ZIP downloads directly, search across both services, export Markdown for Obsidian, browse an offline HTML viewer, or prepare a conversation to continue in another assistant.

The tool is written in Python, uses only the standard library, and never sends conversations over the network.

## Why

Account exports are useful backups, but their JSON is awkward to read. ChatGPT stores edited and regenerated messages as a tree, and Claude uses a different structure with repeated text fields. People have described the missing export experience in [ChatGPT still can't export a full conversation to PDF or Markdown](https://www.reddit.com/r/ChatGPT/comments/1q5jjxm/chatgpt_still_cant_export_a_full_conversation_to/) and the desire to carry conversations between assistants in [this r/ChatGPT discussion](https://www.reddit.com/r/ChatGPT/comments/1yeuegj/ever_started_a_useful_conversation_in_claude_and/).

This is an independent implementation inspired by converters such as [chatgpt-to-markdown](https://github.com/sanand0/chatgpt-to-markdown). It adds combined ChatGPT and Claude support, ranked search, incremental exports, and size-limited handoff prompts.

## Installation

Requires Python 3.9 or later.

```bash
pip install "git+https://github.com/camdenbentley/chat-archive.git"
```

From a local clone:

```bash
pip install .
# Or run without installing:
PYTHONPATH=src python -m chat_archive --help
```

## Getting your data

Request a data export in ChatGPT's data controls or in Claude's privacy settings. Menu locations can change; see the providers' help pages:

- [Export your ChatGPT history](https://help.openai.com/en/articles/7260999-how-do-i-export-my-chatgpt-history-and-data)
- [Export your Claude data](https://support.claude.com/en/articles/9450526-export-your-claude-data)

Each input can be:

- a downloaded **.zip** export, read without extracting it;
- an extracted directory, searched recursively for conversation files;
- an individual **.json** file.

In ZIP archives and directories, the tool reads **conversations.json**, split files such as **conversations-000.json**, and Google Takeout **MyActivity.json** files. Other account files, such as user profiles, are ignored.

### Google Gemini

In [Google Takeout](https://takeout.google.com/), select **My Activity**, choose **Gemini Apps**, and set the activity format to **JSON**. Pass the ZIP file or the extracted directory directly:

```bash
chat-archive list ~/Downloads/takeout.zip --provider gemini
chat-archive show gemini-launch examples/gemini-MyActivity.json --include-branches
```

The usual file is **Takeout/My Activity/Gemini Apps/MyActivity.json**. If your Google account language gives the file a different name, pass that JSON file directly. HTML Takeout exports are not supported.

Gemini records are grouped by their conversation link and sorted chronologically. Older records without a conversation link become separate conversations. The first response is the main answer; additional generated answers are available with **--include-branches**. HTML responses are converted to readable Markdown, and uploaded or generated files are shown as attachment placeholders. Other Google services in the same activity file are ignored. Overlapping Gemini exports are combined, removing duplicate activity records.

## Quick start

The **examples** directory contains synthetic conversations.

```bash
chat-archive list examples/chatgpt.json examples/claude.json
```

```text
claude-packaging	2026-12-24	claude 	  2 messages	Packaging ideas
gpt-shipping	2026-12-21	chatgpt	  2 messages	Holiday shipping plan
gpt-sql	2026-12-18	chatgpt	  2 messages	Practice SQL
```

```bash
chat-archive search shipping examples/chatgpt.json examples/claude.json
```

```text
gpt-shipping | chatgpt | Holiday shipping plan | title
  Holiday shipping plan
gpt-shipping | chatgpt | Holiday shipping plan | message 1, user
  How should I communicate holiday shipping deadlines to customers?
gpt-shipping | chatgpt | Holiday shipping plan | message 2, assistant
  Add the holiday shipping deadline to your homepage, product pages, and order confirmation email.
```

## Continue a conversation elsewhere

```bash
chat-archive handoff gpt-shipping examples/chatgpt.json examples/claude.json
```

```text
Continue the following conversation from ChatGPT.
Title: Holiday shipping plan
## You — 2026-12-21T10:00:00Z

How should I communicate holiday shipping deadlines to customers?

## ChatGPT — 2026-12-21T10:01:00Z

Add the holiday shipping deadline to your homepage, product pages, and order confirmation email.

End of previous conversation. Please wait for my next message.
```

Handoffs default to a maximum of 12,000 characters. If a conversation is too long, the tool keeps the opening user message and as many recent messages as fit, and marks omitted content. This is extractive truncation; no AI summary is generated. Review the prompt before sharing it with another service.

## Export an archive

```bash
chat-archive export examples/chatgpt.json examples/claude.json \
  --output my-archive --format markdown html jsonl
```

Example output from the first export followed by an identical second export:

```text
3 conversation(s); 6 file(s) written, 0 unchanged, 0 deleted, 0 previous file(s) retained.
3 conversation(s); 0 file(s) written, 6 unchanged, 0 deleted, 0 previous file(s) retained.
```

Markdown files live in **conversations/** and include YAML front matter with the title, provider, ID, and dates. **index.md** links to every exported conversation. **viewer.html** is a self-contained browser viewer, and **conversations.jsonl** contains normalized data for other programs.

Repeating an export updates files generated previously. If you edited an exported file, the tool stops and preserves your edits unless you pass **--force**. By default, files for conversations absent from a later export remain in the archive. Use **--prune** to remove those previously managed files. Unmanaged files are not pruned. Add **--dry-run** to preview changes.

On systems that support POSIX permissions, generated files are readable and writable only by their owner.

## More examples

```bash
# Load downloaded archives directly
chat-archive list ~/Downloads/chatgpt-export.zip ~/Downloads/claude-export.zip --limit 0

# Search for an exact phrase in your own messages
chat-archive search '"holiday shipping"' examples/chatgpt.json --role user

# Filter by provider and date, including both boundary dates
chat-archive list examples/chatgpt.json examples/claude.json \
  --provider chatgpt --since 2026-12-20 --until 2026-12-31

# Include regenerated or edited branches
chat-archive show gpt-shipping examples/chatgpt.json --include-branches

# Save a handoff prompt
chat-archive handoff claude-packaging examples/claude.json \
  --max-chars 6000 --output handoff.md

# Get usage statistics as JSON
chat-archive stats examples/chatgpt.json examples/claude.json --json
```

## Commands

| Command | Description |
| --- | --- |
| **list INPUT...** | List conversations, newest first |
| **search QUERY INPUT...** | Search titles and individual messages, ranked with BM25 |
| **show CONVERSATION INPUT...** | Print one conversation as Markdown |
| **handoff CONVERSATION INPUT...** | Build a prompt for continuing one conversation |
| **export INPUT...** | Write an archive directory |
| **stats INPUT...** | Count conversations, messages, words, and activity by month |

Select a conversation by its ID, a unique ID prefix, **provider:ID**, or its exact title. Titles containing spaces need quotes.

Search matches every term within the same message or title. Unquoted terms match word prefixes, so **ship** matches **shipping**. Quoted phrases must match whole words. Use **--any** to match any term, or **--role title** to search only titles.

## Options

### Shared options

Place shared options after the command name.

| Option | Default | Description |
| --- | --- | --- |
| --provider chatgpt, claude or gemini | All | Include only one provider |
| --since DATE | None | Created on or after this UTC date, YYYY-MM-DD |
| --until DATE | None | Created on or before this UTC date, YYYY-MM-DD |
| --title TEXT | None | Case-insensitive title substring |
| --include-tools | Off | Include tool calls and results |
| --include-thinking | Off | Include reasoning content present in the export |
| --include-branches | Off | Append alternative branches after the active conversation |
| --include-attachments | Off | Include extracted text from Claude attachments |
| --include-empty | Off | Include conversations without visible messages |
| --max-mb N | 1024 | Maximum uncompressed size of each JSON file, in MiB |
| --quiet | Off | Hide warnings |

### Command-specific options

| Command | Option | Description |
| --- | --- | --- |
| list, search | --limit N | Maximum results; default 20, 0 for all |
| search | --role ROLE | user, assistant, title, tool, thinking, or internal |
| search | --any | Match any search term |
| list, search, show, stats | --json | Output JSON |
| handoff | --max-chars N | Maximum characters; default 12000, minimum 500 |
| handoff | -o, --output FILE | Save the prompt |
| export | -o, --output DIR | Required output directory |
| export | --format FORMAT... | One or more of markdown, html, jsonl; default markdown |
| export | --prune | Remove previously managed files absent from this export |
| export | --dry-run | Show what would change without writing |
| export, handoff | --force | Overwrite conflicting files; direct input files remain protected |

Exit codes are **0** for success and **2** for errors.

## Behavior and limitations

- ChatGPT conversations follow the active branch identified by **current_node**. Claude conversations with parent links use the current leaf when available, otherwise the latest leaf.
- System and hidden messages are omitted. Images and attachments appear as placeholders; binary attachments are not copied.
- Overlapping exports are deduplicated by provider and conversation ID. The most recently updated version wins.
- All displayed dates are UTC.
- JSON files and ZIP members are decoded one conversation at a time, reducing memory use for large exports. Normalized conversations are still kept in memory for merging and searching.
- The tool reads the main conversation data formats documented by existing exports. Providers may change their export formats; unsupported data produces an error or is left out rather than being treated as ordinary dialogue.
- Exported archives contain private conversations. Store them accordingly.

## Library use

```python
from chat_archive.loader import load
from chat_archive.features import search

conversations = load(["examples/chatgpt.json", "examples/claude.json"])
for hit in search(conversations, "shipping"):
    print(hit.conversation.title, hit.snippet)
```

## Development

```bash
PYTHONPATH=src python -m unittest discover -s tests -v
```

## Contributing

Bug reports and pull requests are welcome. Use synthetic conversations in tests and issue reports rather than private chat exports. Add tests for new behavior and run the test suite before submitting a pull request.

## License

[MIT](LICENSE) © 2026 Camden Bentley.
