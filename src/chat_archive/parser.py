"""Load ChatGPT and Claude account exports into a common representation."""

from __future__ import annotations

import hashlib
import json
import re
import zipfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Optional


class ArchiveError(ValueError):
    """The requested archive or operation is invalid."""


@dataclass
class Message:
    role: str
    text: str
    created: str = ""
    internal: bool = False


@dataclass
class Conversation:
    id: str
    provider: str
    title: str
    created: str = ""
    updated: str = ""
    messages: list[Message] = field(default_factory=list)
    branches: int = 0
    model: str = ""

    @property
    def key(self) -> str:
        return f"{self.provider}:{self.id}"

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class LoadOptions:
    include_tools: bool = False
    include_thinking: bool = False
    include_branches: bool = False
    include_attachments: bool = False
    max_mb: int = 1024


def obj(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def arr(value: Any) -> list:
    return value if isinstance(value, list) else []


def string(value: Any) -> str:
    return value if isinstance(value, str) else ""


def timestamp(value: Any) -> str:
    if value is None or value == "" or isinstance(value, bool):
        return ""
    try:
        if isinstance(value, (int, float)):
            dt = datetime.fromtimestamp(value, tz=timezone.utc)
        elif isinstance(value, str):
            s = value.strip()
            if s.endswith(("Z", "z")):
                s = s[:-1] + "+00:00"
            s = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], s, count=1)
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            dt = dt.astimezone(timezone.utc)
        else:
            return ""
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, OverflowError, OSError):
        return ""


def fence(text: str, language: str = "") -> str:
    tick = chr(96)
    runs = [len(m.group(0)) for m in re.finditer(tick + "+", text)]
    marker = tick * max(3, max(runs, default=0) + 1)
    language = re.sub(r"[^A-Za-z0-9_+.-]", "", language)
    return f"{marker}{language}\n{text}\n{marker}"


def clean(text: str) -> str:
    # ChatGPT private-use citation markers are not useful outside the app.
    text = re.sub("\ue200.*?\ue201", "", text, flags=re.S)
    # Replace unpaired surrogates that cannot be encoded as UTF-8.
    return text.encode("utf-8", errors="replace").decode("utf-8").strip()


def part_text(part: Any) -> str:
    if isinstance(part, str):
        return part
    if not isinstance(part, dict):
        return ""
    kind = string(part.get("content_type")) or string(part.get("type"))
    if kind in ("audio_transcription", "text"):
        return string(part.get("text"))
    if kind in ("image_asset_pointer", "image"):
        return "[Image]"
    if kind == "audio_asset_pointer":
        return "[Audio]"
    if kind == "real_time_user_audio_video_asset_pointer":
        return "[Audio/video]"
    if isinstance(part.get("text"), str):
        return part["text"]
    if kind in ("document", "file"):
        return "[Document]"
    return f"[Unsupported content: {kind}]" if kind else "[Unsupported content]"


def conversation_id(raw: dict, *fields: str) -> str:
    for f in fields:
        v = raw.get(f)
        if isinstance(v, (str, int)) and not isinstance(v, bool) and str(v):
            return clean(str(v))
    data = json.dumps(raw, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()[:20]


def walk(nodes: dict, end: str, warnings: list[str], title: str) -> list[str]:
    path: list[str] = []
    seen: set[str] = set()
    current: Any = end
    while isinstance(current, str) and current:
        if current in seen:
            warnings.append(f"{title}: cycle detected in conversation tree; truncated that branch.")
            break
        if current not in nodes:
            if current != "00000000-0000-4000-8000-000000000000":
                warnings.append(f"{title}: missing parent message; conversation is incomplete.")
            break
        seen.add(current)
        path.append(current)
        current = nodes[current].get("parent")
    path.reverse()
    return path


def add_tree(conv: Conversation, nodes: dict, parsed: dict, preferred: Any,
             options: LoadOptions, warnings: list[str]) -> None:
    order = {k: i for i, k in enumerate(nodes)}
    parents = {n["parent"] for n in nodes.values() if isinstance(n.get("parent"), str)}
    leaves = sorted(
        (k for k in nodes if k not in parents),
        key=lambda k: (timestamp(nodes[k].get("time")), order[k]),
        reverse=True,
    )
    if isinstance(preferred, str) and preferred in nodes:
        end = preferred
    else:
        if nodes:
            warnings.append(f"{conv.title}: active branch not specified or missing; selected the latest branch.")
        end = leaves[0] if leaves else (next(reversed(nodes)) if nodes else "")

    active = walk(nodes, end, warnings, conv.title) if end else []
    covered = set(active)
    conv.messages.extend(parsed[k] for k in active if parsed.get(k) is not None)

    def alternative(path: list[str]) -> None:
        new = [k for k in path if k not in covered and parsed.get(k) is not None]
        covered.update(path)
        if not new:
            return
        conv.branches += 1
        if options.include_branches:
            conv.messages.append(Message("branch", f"Alternative branch {conv.branches}", "", True))
            conv.messages.extend(parsed[k] for k in new)

    active_set = set(active)
    for leaf in leaves:
        if leaf not in active_set:
            alternative(walk(nodes, leaf, warnings, conv.title))
    # Preserve disconnected components, including cycles with no leaf.
    for k in reversed(list(nodes)):
        if k not in covered:
            alternative(walk(nodes, k, warnings, conv.title))


def chatgpt_message(raw: Any, options: LoadOptions) -> Optional[Message]:
    m = obj(raw)
    if not m:
        return None
    role = string(obj(m.get("author")).get("role")) or "unknown"
    content = obj(m.get("content"))
    kind = string(content.get("content_type")) or "text"
    meta = obj(m.get("metadata"))
    recipient = string(m.get("recipient")) or "all"
    channel = string(m.get("channel"))

    thinking = kind in ("thoughts", "reasoning_recap") or channel == "analysis"
    tool = role == "tool" or recipient != "all" or kind in (
        "execution_output", "computer_output", "tether_browsing_display"
    )
    system = role in ("system", "developer") or kind == "user_editable_context"
    hidden = bool(meta.get("is_visually_hidden_from_conversation"))

    if system:
        return None
    if thinking:
        if not options.include_thinking:
            return None
    elif tool:
        if not options.include_tools:
            return None
    elif hidden:
        return None

    pieces: list[str] = []
    if kind == "thoughts":
        for th in arr(content.get("thoughts")):
            if isinstance(th, dict):
                pieces.append("\n".join(x for x in (string(th.get("summary")), string(th.get("content"))) if x))
            elif isinstance(th, str):
                pieces.append(th)
    elif kind == "code":
        code = string(content.get("text")) or "\n".join(part_text(p) for p in arr(content.get("parts")))
        if code:
            pieces.append(fence(code, string(content.get("language"))))
    else:
        pieces.extend(part_text(p) for p in arr(content.get("parts")))
        if not any(pieces):
            for name in ("text", "content", "result"):
                if isinstance(content.get(name), str) and content[name]:
                    pieces.append(content[name])
                    break

    for attachment in arr(meta.get("attachments")):
        a = obj(attachment)
        name = string(a.get("name")) or string(a.get("file_name"))
        if name:
            pieces.append(f"[Attachment: {name}]")

    text = clean("\n\n".join(p for p in pieces if p))
    if not text:
        return None
    if thinking:
        role = "thinking"
    elif tool:
        role = "tool"
    return Message(role, text, timestamp(m.get("create_time")), internal=tool or thinking)


def claude_message(raw: Any, options: LoadOptions) -> Optional[Message]:
    m = obj(raw)
    role = string(m.get("sender")) or string(m.get("role")) or "unknown"
    if role == "human":
        role = "user"
    result: list[str] = []
    visible = False
    has_text = False
    for block in arr(m.get("content")):
        if isinstance(block, str):
            if block:
                result.append(block)
                has_text = visible = True
            continue
        b = obj(block)
        kind = string(b.get("type"))
        if kind == "text":
            t = string(b.get("text"))
            if t:
                result.append(t)
                has_text = visible = True
        elif kind == "thinking" and options.include_thinking:
            t = string(b.get("thinking")) or string(b.get("text"))
            if not t:
                t = "\n".join(string(obj(s).get("summary")) or string(s) for s in arr(b.get("summaries")))
            if t.strip():
                result.append("[Thinking]\n" + t)
        elif kind == "tool_use" and options.include_tools:
            name = string(b.get("name")) or "tool"
            result.append(f"[Tool call: {name}]\n" + fence(
                json.dumps(b.get("input"), ensure_ascii=False, indent=2), "json"))
        elif kind == "tool_result" and options.include_tools:
            value = b.get("content")
            if isinstance(value, str):
                t = value
            elif isinstance(value, list):
                t = "\n".join(string(obj(x).get("text")) or json.dumps(x, ensure_ascii=False) for x in value)
            else:
                t = json.dumps(value, ensure_ascii=False)
            result.append("[Tool result]\n" + fence(t))
        elif kind in ("image", "document"):
            result.append(part_text(b))
            visible = True

    fallback = string(m.get("text"))
    if not has_text and fallback.strip():
        result.insert(0, fallback)
        visible = True

    for a in arr(m.get("attachments")):
        a = obj(a)
        name = string(a.get("file_name")) or string(a.get("name")) or "attachment"
        result.append(f"[Attachment: {name}]")
        visible = True
        extracted = string(a.get("extracted_content"))
        if options.include_attachments and extracted.strip():
            result.append(fence(extracted))
    for f in arr(m.get("files")):
        f = obj(f)
        name = string(f.get("file_name")) or string(f.get("name"))
        if name:
            result.append(f"[Attachment: {name}]")
            visible = True

    text = clean("\n\n".join(x for x in result if x))
    if not text:
        return None
    return Message(role if visible else "internal", text, timestamp(m.get("created_at")), internal=not visible)


def finish(conv: Conversation) -> Conversation:
    dates = [m.created for m in conv.messages if m.created]
    if not conv.created and dates:
        conv.created = min(dates)
    if not conv.updated:
        conv.updated = max(dates + ([conv.created] if conv.created else []), default="")
    return conv


def parse_chatgpt(raw: dict, options: LoadOptions, warnings: list[str]) -> Conversation:
    conv = Conversation(
        id=conversation_id(raw, "conversation_id", "id"),
        provider="chatgpt",
        title=clean(string(raw.get("title"))) or "Untitled conversation",
        created=timestamp(raw.get("create_time")),
        updated=timestamp(raw.get("update_time")),
        model=clean(string(raw.get("default_model_slug"))),
    )
    mapping = raw.get("mapping")
    if not isinstance(mapping, dict):
        raise ArchiveError(f"{conv.title}: ChatGPT mapping must be an object")
    nodes, parsed = {}, {}
    for k, value in mapping.items():
        if not isinstance(value, dict):
            raise ArchiveError(f"{conv.title}: invalid mapping node '{k}'")
        m = obj(value.get("message"))
        nodes[k] = {"parent": value.get("parent"), "time": m.get("create_time")}
        parsed[k] = chatgpt_message(m, options)
    add_tree(conv, nodes, parsed, raw.get("current_node"), options, warnings)
    return finish(conv)


def parse_claude(raw: dict, options: LoadOptions, warnings: list[str]) -> Conversation:
    conv = Conversation(
        id=conversation_id(raw, "uuid", "id"),
        provider="claude",
        title=clean(string(raw.get("name"))) or "Untitled conversation",
        created=timestamp(raw.get("created_at")),
        updated=timestamp(raw.get("updated_at")),
    )
    messages = raw.get("chat_messages")
    if not isinstance(messages, list) or any(not isinstance(m, dict) for m in messages):
        raise ArchiveError(f"{conv.title}: Claude chat_messages must be a list of objects")
    ids = [string(m.get("uuid")) for m in messages]
    idset = set(ids)
    linked = any(string(m.get("parent_message_uuid")) in idset and m.get("parent_message_uuid")
                 for m in messages)
    if linked and all(ids) and len(idset) == len(ids):
        nodes = {mid: {"parent": m.get("parent_message_uuid"), "time": m.get("created_at")}
                 for mid, m in zip(ids, messages)}
        parsed = {mid: claude_message(m, options) for mid, m in zip(ids, messages)}
        preferred = raw.get("current_leaf_message_uuid") or raw.get("current_message_uuid")
        if not isinstance(preferred, str) or preferred not in nodes:
            parents = {n["parent"] for n in nodes.values() if isinstance(n["parent"], str)}
            leaves = [(timestamp(nodes[k]["time"]), i, k) for i, k in enumerate(ids) if k not in parents]
            preferred = max(leaves)[2] if leaves else ids[-1]
        add_tree(conv, nodes, parsed, preferred, options, warnings)
    else:
        for m in messages:
            msg = claude_message(m, options)
            if msg:
                conv.messages.append(msg)
    return finish(conv)
