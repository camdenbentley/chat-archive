"""Command-line interface for chat-archive."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Optional

from . import __version__
from .export import atomic_write, export
from .features import filter_conversations, handoff, line, markdown, resolve, search, stats, terminal
from .loader import load
from .parser import ArchiveError, LoadOptions


def nonnegative(value: str) -> int:
    try:
        n = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if n < 0:
        raise argparse.ArgumentTypeError("must be zero or greater")
    return n


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="chat-archive",
        description="Search, read, export, and continue ChatGPT, Claude and Gemini conversations offline.",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--provider", choices=["chatgpt", "claude", "gemini"], help="include only this provider")
    common.add_argument("--since", metavar="DATE", help="conversations created on or after YYYY-MM-DD (UTC)")
    common.add_argument("--until", metavar="DATE", help="conversations created on or before YYYY-MM-DD (UTC)")
    common.add_argument("--title", metavar="TEXT", help="case-insensitive title substring")
    common.add_argument("--include-tools", action="store_true", help="include tool calls and tool results")
    common.add_argument("--include-thinking", action="store_true", help="include exported reasoning content")
    common.add_argument("--include-branches", action="store_true",
                        help="include edited or regenerated alternative branches after the active branch")
    common.add_argument("--include-attachments", action="store_true",
                        help="include extracted text of Claude attachments (names are always shown)")
    common.add_argument("--include-empty", action="store_true", help="include conversations with no visible messages")
    common.add_argument("--max-mb", type=int, default=1024, metavar="N",
                        help="maximum size of each input JSON file in MiB (default: 1024)")
    common.add_argument("--quiet", action="store_true", help="suppress warnings")

    def command(name: str, help_text: str, selector: Optional[str] = None):
        c = sub.add_parser(name, parents=[common], help=help_text, description=help_text)
        if selector:
            c.add_argument("selector", metavar=selector,
                           help="search terms; quote words together for an exact phrase" if name == "search"
                           else "conversation ID, unique ID prefix, provider:ID, or exact title")
        c.add_argument("inputs", nargs="+", metavar="INPUT",
                       help="conversation JSON file, downloaded ZIP, or extracted export directory")
        return c

    ls = command("list", "List conversations, newest first.")
    ls.add_argument("--limit", type=nonnegative, default=20, help="maximum results; 0 means all (default: 20)")
    ls.add_argument("--json", action="store_true", help="output JSON")

    se = command("search", "Search message text and conversation titles.", "QUERY")
    se.add_argument("--role", choices=["user", "assistant", "title", "tool", "thinking", "internal"],
                    help="restrict the search to a role or to titles")
    se.add_argument("--any", action="store_true", dest="match_any", help="match any search term instead of all")
    se.add_argument("--limit", type=nonnegative, default=20, help="maximum results; 0 means all (default: 20)")
    se.add_argument("--json", action="store_true", help="output JSON")

    sh = command("show", "Print one conversation.", "CONVERSATION")
    sh.add_argument("--json", action="store_true", help="output normalized JSON")

    ho = command("handoff", "Create a size-limited prompt for continuing a conversation elsewhere.", "CONVERSATION")
    ho.add_argument("--max-chars", type=int, default=12000, help="maximum output characters (default: 12000)")
    ho.add_argument("-o", "--output", metavar="FILE", help="save the prompt to a private file")
    ho.add_argument("--force", action="store_true", help="overwrite an existing output file, but never an input")

    ex = command("export", "Export conversations to a Markdown archive, HTML viewer, or JSONL.")
    ex.add_argument("-o", "--output", required=True, metavar="DIR", help="output directory")
    ex.add_argument("--format", nargs="+", choices=["markdown", "html", "jsonl"], default=["markdown"],
                    dest="formats", help="one or more formats (default: markdown)")
    ex.add_argument("--force", action="store_true", help="overwrite conflicting output files")
    ex.add_argument("--prune", action="store_true",
                    help="delete previously managed output files not included in this export")
    ex.add_argument("--dry-run", action="store_true", help="report changes without writing files")

    st = command("stats", "Summarize conversation counts, activity by month, and common words.")
    st.add_argument("--json", action="store_true", help="output JSON")
    return p


def dump(value) -> None:
    print(json.dumps(value, indent=2, ensure_ascii=False))


def run(args: argparse.Namespace) -> int:
    warnings: list[str] = []
    options = LoadOptions(
        include_tools=args.include_tools,
        include_thinking=args.include_thinking,
        include_branches=args.include_branches,
        include_attachments=args.include_attachments,
        max_mb=args.max_mb,
    )
    conversations = load(args.inputs, options, warnings)
    conversations = filter_conversations(
        conversations, args.provider, args.since, args.until, args.title, args.include_empty
    )
    if not args.quiet:
        for w in warnings:
            print("warning: " + line(w), file=sys.stderr)

    if args.command == "list":
        shown = conversations[:args.limit] if args.limit else conversations
        if args.json:
            dump([{k: v for k, v in c.to_dict().items() if k != "messages"} |
                  {"messages": len(c.messages)} for c in shown])
        else:
            if not shown:
                print("No conversations found.")
            for c in shown:
                print(f"{c.id}\t{c.created[:10] or 'undated':10}\t{c.provider:7}\t"
                      f"{len(c.messages):3} messages\t{line(c.title)}")
    elif args.command == "search":
        hits = search(conversations, args.selector, args.role, args.match_any, args.limit)
        if args.json:
            dump([h.to_dict() for h in hits])
        elif not hits:
            print("No matches found.")
        else:
            for h in hits:
                c = h.conversation
                location = "title" if h.message_index is None else f"message {h.message_index + 1}, {h.role}"
                print(f"{c.id} | {c.provider} | {line(c.title)} | {location}")
                print(f"  {h.snippet}")
    elif args.command == "show":
        c = resolve(conversations, args.selector)
        if args.json:
            dump(c.to_dict())
        else:
            sys.stdout.write(terminal(markdown(c)))
    elif args.command == "handoff":
        c = resolve(conversations, args.selector)
        result = handoff(c, args.max_chars)
        if args.output:
            out = Path(args.output).expanduser()
            if out.is_symlink():
                raise ArchiveError(f"{out}: refusing to write through a symbolic link")
            for src in args.inputs:
                source = Path(src).expanduser()
                if out.resolve() == source.resolve() or (
                    out.exists() and source.exists() and os.path.samefile(out, source)
                ):
                    raise ArchiveError(f"{out}: refusing to overwrite an input file")
                if source.is_dir():
                    try:
                        out.resolve().relative_to(source.resolve())
                    except ValueError:
                        continue
                    from .loader import is_conversation_file
                    if is_conversation_file(out.name):
                        raise ArchiveError(f"{out}: refusing to overwrite an input conversation file")
            if out.exists() and not args.force:
                raise ArchiveError(f"{out}: already exists; use --force to overwrite")
            atomic_write(out, result.encode("utf-8", errors="replace"))
        else:
            sys.stdout.write(terminal(result))
    elif args.command == "export":
        result = export(conversations, args.output, args.formats, args.force,
                        args.prune, args.dry_run, args.inputs)
        prefix = "Dry run: " if args.dry_run else ""
        print(f"{prefix}{result['conversations']} conversation(s); {result['written']} file(s) "
              f"{'to write' if args.dry_run else 'written'}, {result['unchanged']} unchanged, "
              f"{result['deleted']} {'to delete' if args.dry_run else 'deleted'}, "
              f"{result['retained']} previous file(s) retained.")
    elif args.command == "stats":
        s = stats(conversations)
        if args.json:
            dump(s)
        else:
            print(f"{s['conversations']} conversation(s), {s['messages']} message(s), {s['words']} word(s)")
            for provider, values in s["providers"].items():
                print(f"  {provider}: {values['conversations']} conversation(s), "
                      f"{values['messages']} message(s), {values['words']} word(s)")
            print("Months:")
            for month, count in s["months"].items():
                print(f"  {month}: {count}")
            if s["common_user_words"]:
                print("Common words in your messages: " +
                      ", ".join(f"{x['word']} ({x['count']})" for x in s["common_user_words"]))
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return run(args)
    except (ArchiveError, OSError) as exc:
        print(f"chat-archive: error: {line(str(exc))}", file=sys.stderr)
        return 2
    except BrokenPipeError:
        try:
            sys.stdout = open(os.devnull, "w")
        except OSError:
            pass
        return 0
