"""Read JSON files, ZIP archives, and exported directories without extracting them."""

from __future__ import annotations

import json
import re
import zipfile
import zlib
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Callable, Optional

from .streaming import AmbiguousRoot, Stream
from .gemini import build_conversations, is_activity, is_gemini
from .parser import ArchiveError, Conversation, LoadOptions, parse_chatgpt, parse_claude


def is_conversation_file(name: str) -> bool:
    p = PurePosixPath(name.replace("\\", "/"))
    if "__MACOSX" in p.parts or p.name.startswith("._"):
        return False
    if p.name.casefold() == "myactivity.json":
        return True
    return bool(re.fullmatch(r"conversations(?:[-_]\d+)?\.json", p.name, flags=re.I))


def load(paths: list[str], options: Optional[LoadOptions] = None,
         warnings: Optional[list[str]] = None) -> list[Conversation]:
    options = options or LoadOptions()
    warnings = warnings if warnings is not None else []
    if options.max_mb < 1:
        raise ArchiveError("--max-mb must be at least 1")
    limit = options.max_mb * 1024 * 1024
    merged: dict[str, Conversation] = {}
    seen: set[str] = set()
    gemini_records: list[dict] = []

    def consume(opener: Callable[[], BinaryIO], label: str, discovered_name: str = "") -> None:
        undo: dict[str, Optional[Conversation]] = {}
        gemini_start = len(gemini_records)
        skipped = 0

        def add(n: int, raw: object, track: bool = True) -> None:
            nonlocal skipped
            if not isinstance(raw, dict):
                raise ArchiveError(f"{label}: conversation {n} is not an object")
            if "mapping" in raw:
                conv = parse_chatgpt(raw, options, warnings)
            elif "chat_messages" in raw:
                conv = parse_claude(raw, options, warnings)
            elif is_gemini(raw):
                gemini_records.append(raw)
                return
            elif is_activity(raw):
                skipped += 1
                return
            else:
                raise ArchiveError(f"{label}: conversation {n} is not in ChatGPT, Claude or Gemini format")
            old = merged.get(conv.key)
            if track and conv.key not in undo:
                undo[conv.key] = old
            if old is None or conv.updated >= old.updated:
                merged[conv.key] = conv

        warning_count = len(warnings)
        try:
            with opener() as f:
                stream = Stream(f, label, limit, options.max_mb)
                for n, raw in enumerate(stream.conversations(), 1):
                    add(n, raw)
        except AmbiguousRoot:
            # Unusual wrapper objects must be read completely to determine their meaning.
            del gemini_records[gemini_start:]
            skipped = 0
            for key, old in undo.items():
                if old is None:
                    merged.pop(key, None)
                else:
                    merged[key] = old
            warnings[:] = warnings[:warning_count]
            with opener() as f:
                data = f.read(limit + 1)
            if len(data) > limit:
                raise ArchiveError(f"{label}: exceeds --max-mb {options.max_mb}")
            try:
                value = json.loads(data.decode("utf-8-sig"))
            except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
                raise ArchiveError(f"{label}: invalid JSON: {exc}") from exc
            if "mapping" in value or "chat_messages" in value:
                values = [value]
            elif isinstance(value.get("conversations"), list):
                values = value["conversations"]
            else:
                raise ArchiveError(f"{label}: unrecognized conversation export")
            for n, raw in enumerate(values, 1):
                add(n, raw, track=False)
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
            raise ArchiveError(f"{label}: invalid JSON: {exc}") from exc
        if skipped:
            gemini_count = len(gemini_records) - gemini_start
            # A full Takeout contains separate activity files for many other Google services.
            automatic_other = (
                PurePosixPath(discovered_name.replace("\\", "/")).name.casefold() == "myactivity.json"
                and gemini_count == 0
            )
            if not automatic_other:
                warnings.append(f"{label}: ignored {skipped} Google activity record(s) from other services.")

    def read_zip(path: Path) -> None:
        try:
            with zipfile.ZipFile(path) as z:
                members = [i for i in z.infolist() if not i.is_dir() and is_conversation_file(i.filename)]
                if not members:
                    raise ArchiveError(f"{path}: ZIP contains no conversation files (conversations.json, split conversation files or Gemini MyActivity.json); for Google Takeout, export My Activity as JSON")
                for info in sorted(members, key=lambda i: i.filename):
                    label = f"{path}!{info.filename}"
                    if info.file_size > limit:
                        raise ArchiveError(f"{label}: exceeds --max-mb {options.max_mb}")
                    consume(lambda info=info: z.open(info), label, info.filename)
        except (zipfile.BadZipFile, RuntimeError, NotImplementedError, zlib.error, EOFError) as exc:
            raise ArchiveError(f"{path}: cannot read ZIP: {exc}") from exc

    for name in paths:
        path = Path(name).expanduser()
        if path.is_dir():
            candidates = sorted(
                p for p in path.rglob("*.json")
                if p.is_file() and is_conversation_file(p.relative_to(path).as_posix())
            )
            if not candidates:
                raise ArchiveError(f"{path}: no conversation JSON files found; pass ZIP files directly, or export Google Takeout My Activity as JSON")
        elif path.exists():
            candidates = [path]
        else:
            raise ArchiveError(f"{path}: file or directory not found")
        for p in candidates:
            source = str(p.resolve())
            if source in seen:
                continue
            seen.add(source)
            if zipfile.is_zipfile(p):
                read_zip(p)
            else:
                consume(lambda p=p: p.open("rb"), str(p), p.name if path.is_dir() else "")
    for conv in build_conversations(gemini_records, options):
        merged[conv.key] = conv
    # Remove repeated warnings while preserving their order.
    warnings[:] = list(dict.fromkeys(warnings))
    return sorted(merged.values(), key=lambda c: (c.created, c.provider, c.id), reverse=True)
