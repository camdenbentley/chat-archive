"""Read JSON files, ZIP archives, and exported directories without extracting them."""

from __future__ import annotations

import json
import re
import zipfile
import zlib
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Callable, Optional

from .streaming import AmbiguousRoot, Stream
from .parser import ArchiveError, Conversation, LoadOptions, parse_chatgpt, parse_claude


def is_conversation_file(name: str) -> bool:
    p = PurePosixPath(name.replace("\\", "/"))
    if "__MACOSX" in p.parts or p.name.startswith("._"):
        return False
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

    def consume(opener: Callable[[], BinaryIO], label: str) -> None:
        undo: dict[str, Optional[Conversation]] = {}

        def add(n: int, raw: object, track: bool = True) -> None:
            if not isinstance(raw, dict):
                raise ArchiveError(f"{label}: conversation {n} is not an object")
            if "mapping" in raw:
                conv = parse_chatgpt(raw, options, warnings)
            elif "chat_messages" in raw:
                conv = parse_claude(raw, options, warnings)
            else:
                raise ArchiveError(f"{label}: conversation {n} is neither ChatGPT nor Claude format")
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

    def read_zip(path: Path) -> None:
        try:
            with zipfile.ZipFile(path) as z:
                members = [i for i in z.infolist() if not i.is_dir() and is_conversation_file(i.filename)]
                if not members:
                    raise ArchiveError(f"{path}: ZIP contains no conversations.json or split conversation files")
                for info in sorted(members, key=lambda i: i.filename):
                    label = f"{path}!{info.filename}"
                    if info.file_size > limit:
                        raise ArchiveError(f"{label}: exceeds --max-mb {options.max_mb}")
                    consume(lambda info=info: z.open(info), label)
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
                raise ArchiveError(f"{path}: no conversation JSON files found; pass ZIP files directly")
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
                consume(lambda p=p: p.open("rb"), str(p))
    # Remove repeated warnings while preserving their order.
    warnings[:] = list(dict.fromkeys(warnings))
    return sorted(merged.values(), key=lambda c: (c.created, c.provider, c.id), reverse=True)
