"""Incrementally decode conversation exports without loading an entire file."""

from __future__ import annotations

import codecs
import json
import re
from typing import Any, BinaryIO, Iterator

from .gemini import is_activity
from .parser import ArchiveError

CHUNK_SIZE = 64 * 1024
_NUM_END = re.compile(r'[^0-9eE+.\-]')
_NON_WS = re.compile(r"[^ \t\r\n]")
SINGLE_KEYS = ("mapping", "chat_messages")


class AmbiguousRoot(Exception):
    """The root object's meaning depends on fields read after its conversations."""


class Stream:
    def __init__(self, stream: BinaryIO, label: str, limit: int, max_mb: int,
                 chunk_size: int = CHUNK_SIZE):
        self.stream = stream
        self.label = label
        self.limit = limit
        self.max_mb = max_mb
        self.chunk_size = chunk_size
        self.decoder = codecs.getincrementaldecoder("utf-8-sig")()
        self.json = json.JSONDecoder()
        self.buf = ""
        self.pos = 0
        self.eof = False
        self.total = 0
        self.base_line = 1
        self.base_col = 1

    def fill(self, minimum: int = 0) -> bool:
        if self.eof:
            return False
        if self.pos:
            discarded = self.buf[:self.pos]
            newlines = discarded.count("\n")
            if newlines:
                self.base_line += newlines
                self.base_col = len(discarded) - discarded.rfind("\n")
            else:
                self.base_col += len(discarded)
            self.buf = self.buf[self.pos:]
            self.pos = 0
        parts = [self.buf]
        received = 0
        before = self.total
        while not self.eof:
            size = min(self.chunk_size, self.limit - self.total + 1)
            data = self.stream.read(size)
            if not data:
                self.eof = True
                parts.append(self.decoder.decode(b"", final=True))
                break
            self.total += len(data)
            if self.total > self.limit:
                raise ArchiveError(f"{self.label}: exceeds --max-mb {self.max_mb}")
            text = self.decoder.decode(data)
            parts.append(text)
            received += len(text)
            if received > 0 and self.total - before >= minimum:
                break
        self.buf = "".join(parts)
        return True

    def peek(self) -> str:
        while True:
            match = _NON_WS.search(self.buf, self.pos)
            if match:
                self.pos = match.start()
                return self.buf[self.pos]
            self.pos = len(self.buf)
            if not self.fill():
                return ""

    def error(self, message: str) -> ArchiveError:
        prefix = self.buf[:self.pos]
        newlines = prefix.count("\n")
        line = self.base_line + newlines
        col = len(prefix) - prefix.rfind("\n") if newlines else self.base_col + len(prefix)
        return ArchiveError(f"{self.label}: invalid JSON: {message}: line {line} column {col}")

    def take(self, expected: str) -> None:
        if self.peek() != expected:
            raise self.error(f"expected '{expected}'" if self.peek() else "unexpected end of file")
        self.pos += 1

    def value(self) -> Any:
        if not self.peek():
            raise self.error("unexpected end of file")
        while True:
            try:
                value, end = self.json.raw_decode(self.buf, self.pos)
            except json.JSONDecodeError as exc:
                if not self.eof:
                    self.fill(max(self.chunk_size, len(self.buf) - self.pos))
                    continue
                # Convert the decoder error to an absolute location in the file.
                self.pos = min(exc.pos, len(self.buf))
                raise self.error(exc.msg) from exc
            # A number may be split across chunks, including at its decimal point or exponent.
            incomplete_number = (
                self.buf[self.pos] in "-0123456789"
                and _NUM_END.search(self.buf, end) is None
            )
            if (end == len(self.buf) or incomplete_number) and not self.eof:
                self.fill(max(self.chunk_size, len(self.buf) - self.pos))
                continue
            self.pos = end
            return value

    def array(self) -> Iterator[Any]:
        self.take("[")
        if self.peek() == "]":
            self.pos += 1
            return
        while True:
            yield self.value()
            c = self.peek()
            if c == "]":
                self.pos += 1
                return
            self.take(",")

    def conversations(self) -> Iterator[Any]:
        first = self.peek()
        if first == "[":
            yield from self.array()
        elif first == "{":
            self.pos += 1
            root: dict = {}
            wrapper = False
            ambiguous = False
            single = False
            if self.peek() != "}":
                while True:
                    if self.peek() != '"':
                        raise self.error("expected an object key")
                    key = self.value()
                    self.take(":")
                    if key in SINGLE_KEYS:
                        single = True
                        if wrapper:
                            ambiguous = True
                    if key == "conversations" and wrapper:
                        ambiguous = True
                        # Standard JSON uses the last value of a repeated key.
                        self.value()
                    elif key == "conversations" and self.peek() == "[" and not single:
                        wrapper = True
                        # The remaining wrapper metadata does not affect the imported conversations.
                        root = {}
                        yield from self.array()
                    else:
                        value = self.value()
                        if not wrapper or key in SINGLE_KEYS:
                            root[key] = value
                    c = self.peek()
                    if c == "}":
                        break
                    self.take(",")
            self.take("}")
            if ambiguous:
                raise AmbiguousRoot()
            if not wrapper:
                if single or is_activity(root):
                    yield root
                else:
                    raise ArchiveError(f"{self.label}: unrecognized conversation export")
            elif any(k in root for k in SINGLE_KEYS):
                raise AmbiguousRoot()
        else:
            # Preserve the distinction between invalid JSON and a valid non-list value.
            value = self.value()
            if self.peek():
                raise self.error("extra data")
            if not isinstance(value, list):
                raise ArchiveError(f"{self.label}: expected a list of conversations")
        if self.peek():
            raise self.error("extra data")

