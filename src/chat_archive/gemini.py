"""Import Gemini Apps activity from Google Takeout JSON exports."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Optional
from urllib.parse import urlsplit

from .parser import Conversation, LoadOptions, Message, arr, clean, fence, finish, obj, string, timestamp


def is_activity(raw: dict) -> bool:
    return "time" in raw and "title" in raw and (
        "header" in raw or isinstance(raw.get("products"), list)
    )


def activity_urls(raw: dict) -> list[str]:
    urls = []
    for detail in arr(raw.get("details")):
        u = string(obj(detail).get("url"))
        if u:
            urls.append(u)
    u = string(raw.get("titleUrl"))
    if u:
        urls.append(u)
    return urls


def split_url(url: str):
    try:
        p = urlsplit(url)
        return p if p.scheme.lower() in ("http", "https") else None
    except ValueError:
        return None


def gemini_host(url: str) -> bool:
    p = split_url(url)
    return bool(p and p.netloc.lower() in ("gemini.google.com", "bard.google.com"))


def conversation_link(raw: dict) -> Optional[str]:
    for url in activity_urls(raw):
        p = split_url(url)
        if p is None:
            continue
        path = p.path.strip("/").split("/")
        host = p.netloc.lower()
        cid = ""
        if host == "gemini.google.com":
            if len(path) >= 2 and path[0] in ("app", "share", "c"):
                cid = path[1]
            elif len(path) >= 3 and path[0] == "gem":
                cid = path[2]
        elif host == "bard.google.com" and len(path) >= 2 and path[0] == "chat":
            cid = path[1]
        if re.fullmatch(r"[A-Za-z0-9_-]+", cid):
            return cid
    return None


def is_gemini(raw: dict) -> bool:
    if not is_activity(raw):
        return False
    names = [string(raw.get("header"))] + [string(p) for p in arr(raw.get("products"))]
    for name in names:
        n = name.casefold()
        if n in ("bard", "gemini apps") or re.search(r"\bgemini\b", n):
            return True
    return any(gemini_host(u) for u in activity_urls(raw))


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()[:20]


class HTMLText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.hidden = 0
        self.pre = 0
        self.pre_text: list[str] = []
        self.language = ""
        self.lists: list[list] = []
        self.links: list[tuple[str, int]] = []
        self.inline_code = 0

    def append(self, text: str) -> None:
        self.out.append(text)

    def block(self) -> None:
        self.append("\n\n")

    def handle_starttag(self, tag: str, attrs: list) -> None:
        a = dict(attrs)
        if tag in ("script", "style"):
            self.hidden += 1
            return
        if self.hidden:
            return
        if tag == "pre":
            if self.pre == 0:
                self.pre_text = []
                self.language = ""
            self.pre += 1
            return
        if self.pre:
            if tag == "code":
                for cls in (a.get("class") or "").split():
                    if cls.startswith("language-"):
                        self.language = cls[len("language-"):]
            elif tag == "br":
                self.pre_text.append("\n")
            return
        tick = chr(96)
        if tag == "br":
            self.append("\n")
        elif tag in ("ul", "ol"):
            self.lists.append([tag, 0])
        elif tag == "li":
            self.append("\n" + "  " * max(0, len(self.lists) - 1))
            if self.lists:
                self.lists[-1][1] += 1
                self.append(f"{self.lists[-1][1]}. " if self.lists[-1][0] == "ol" else "- ")
            else:
                self.append("- ")
        elif re.fullmatch(r"h[1-6]", tag):
            self.block()
            self.append("#" * int(tag[1]) + " ")
        elif tag in ("p", "div", "section", "article", "blockquote"):
            if self.lists and tag == "p":
                pass
            else:
                self.block()
                if tag == "blockquote":
                    self.append("> ")
        elif tag in ("strong", "b"):
            self.append("**")
        elif tag in ("em", "i"):
            self.append("*")
        elif tag == "code":
            self.inline_code += 1
            self.append(tick)
        elif tag == "a":
            href = a.get("href") or ""
            p = split_url(href)
            safe = href if p or href.lower().startswith("mailto:") else ""
            self.links.append((safe, len(self.out)))
            if safe:
                self.append("[")
        elif tag == "img":
            alt = a.get("alt") or ""
            self.append(f"[Image: {alt}]" if alt else "[Image]")
        elif tag == "hr":
            self.append("\n\n---\n\n")
        elif tag == "tr":
            self.append("\n| ")
        elif tag == "table":
            self.block()

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style"):
            self.hidden = max(0, self.hidden - 1)
            return
        if self.hidden:
            return
        if tag == "pre" and self.pre:
            self.pre -= 1
            if not self.pre:
                self.block()
                self.append(fence("".join(self.pre_text).rstrip("\n"), self.language))
                self.block()
            return
        if self.pre:
            return
        tick = chr(96)
        if tag in ("ul", "ol"):
            if self.lists:
                self.lists.pop()
            if not self.lists:
                self.block()
        elif tag in ("p", "div", "section", "article", "blockquote") or re.fullmatch(r"h[1-6]", tag):
            if not (self.lists and tag == "p"):
                self.block()
        elif tag in ("strong", "b"):
            self.append("**")
        elif tag in ("em", "i"):
            self.append("*")
        elif tag == "code":
            if self.inline_code:
                self.inline_code -= 1
                self.append(tick)
        elif tag == "a" and self.links:
            href, start = self.links.pop()
            if href:
                label = "".join(self.out[start + 1:])
                if not label.strip():
                    self.out[start:] = [href]
                else:
                    target = href.replace(" ", "%20").replace("(", "%28").replace(")", "%29")
                    self.append(f"]({target})")
        elif tag in ("td", "th"):
            self.append(" | ")
        elif tag == "table":
            self.block()

    def handle_data(self, data: str) -> None:
        if self.hidden:
            return
        if self.pre:
            self.pre_text.append(data)
        else:
            self.append(re.sub(r"\s+", " ", data))

    def result(self) -> str:
        text = "".join(self.out)
        # Normalize surrounding whitespace while preserving code block contents.
        lines = text.split("\n")
        result: list[str] = []
        marker = ""
        for line in lines:
            stripped = line.strip()
            if marker:
                result.append(line)
                if stripped == marker:
                    marker = ""
                continue
            m = re.match(r"^(" + chr(96) + r"{3,})", stripped)
            if m and not stripped[len(m.group(1)):].endswith(m.group(1)):
                marker = m.group(1)
                result.append(stripped)
                continue
            line = line.rstrip()
            if not re.match(r"\s+(?:- |\d+\. )", line):
                line = line.lstrip()
            if not line and (not result or not result[-1]):
                continue
            result.append(line)
        return clean("\n".join(result))


def html_to_text(value: str) -> str:
    parser = HTMLText()
    parser.feed(value)
    parser.close()
    if parser.pre:
        parser.append(fence("".join(parser.pre_text).rstrip("\n"), parser.language))
    return parser.result()


def precise_time(raw: dict) -> Optional[datetime]:
    value = raw.get("time")
    if not timestamp(value):
        return None
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, tz=timezone.utc)
        s = str(value).strip()
        if s.endswith(("Z", "z")):
            s = s[:-1] + "+00:00"
        s = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], s, count=1)
        d = datetime.fromisoformat(s)
        return d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d.astimezone(timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def canonical(raw: dict) -> str:
    return json.dumps(raw, sort_keys=True, ensure_ascii=True, separators=(",", ":"))


IGNORED_EVENTS = {"used gemini apps", "used gemini", "visited gemini apps", "used bard"}


def turn(raw: dict, alternatives: list[str]) -> list[Message]:
    when = timestamp(raw.get("time"))
    title = clean(string(raw.get("title")))
    responses: list[str] = []
    for item in arr(raw.get("safeHtmlItem")):
        html = string(obj(item).get("html"))
        if html.strip():
            converted = html_to_text(html)
            if converted:
                responses.append(converted)

    uploads: list[str] = []
    generated = [clean(x) for x in arr(raw.get("attachedFiles")) if isinstance(x, str) and x.strip()]
    canvas = title.casefold().startswith("created gemini canvas")
    canvas_text: list[str] = []
    for sub in arr(raw.get("subtitles")):
        s = obj(sub)
        name = clean(string(s.get("name")))
        if not name:
            continue
        if canvas:
            canvas_text.append(name)
        elif string(s.get("url")) or name.lower().startswith("attached "):
            if name.lower().startswith("attached ") and not string(s.get("url")):
                continue
            uploads.append(name)
    image = clean(string(raw.get("imageFile")))
    if image:
        uploads.append(image)

    if title.casefold() in IGNORED_EVENTS and not responses and not uploads and not generated:
        return []

    prompt = re.sub(r"^(?:Prompted|Submitted query)(?:\s+|$)", "", title, count=1, flags=re.I).strip()
    user_parts = [prompt] if prompt else []
    for name in dict.fromkeys(uploads):
        user_parts.append(f"[Attachment: {name}]")

    messages: list[Message] = []
    if canvas:
        text = "\n\n".join([title] + canvas_text + responses)
        responses = [text]
    elif user_parts:
        messages.append(Message("user", "\n\n".join(user_parts), when))

    answer = responses[0] if responses else ""
    for name in dict.fromkeys(generated):
        if name not in uploads:
            answer += ("\n\n" if answer else "") + f"[Attachment: {name}]"
    if answer:
        messages.append(Message("assistant", clean(answer), when))
    alternatives.extend(responses[1:])
    return messages


def build_conversations(records: list[dict], options: LoadOptions) -> list[Conversation]:
    unique: dict[str, dict] = {}
    for raw in records:
        key = canonical(raw)
        if key not in unique:
            unique[key] = raw
    entries = list(unique.items())

    # Takeout normally lists newest activity first. Reverse ties in that case.
    times = [t for _, r in entries for t in [precise_time(r)] if t is not None]
    if len(times) > 1 and times[0] > times[-1]:
        entries.reverse()
    minimum = datetime.min.replace(tzinfo=timezone.utc)
    entries.sort(key=lambda item: precise_time(item[1]) or minimum)

    groups: dict[str, list[dict]] = {}
    for key, raw in entries:
        cid = conversation_link(raw) or digest(key)
        groups.setdefault(cid, []).append(raw)

    conversations = []
    for cid, group in groups.items():
        conv = Conversation(id=cid, provider="gemini", title="")
        branches: list[Message] = []
        for raw in group:
            alternatives: list[str] = []
            messages = turn(raw, alternatives)
            conv.messages.extend(messages)
            for alt in alternatives:
                conv.branches += 1
                if options.include_branches:
                    branches.append(Message("branch", f"Alternative branch {conv.branches}", "", True))
                    branches.append(Message("assistant", alt, timestamp(raw.get("time"))))
            when = timestamp(raw.get("time"))
            if when:
                if not conv.created or when < conv.created:
                    conv.created = when
                if not conv.updated or when > conv.updated:
                    conv.updated = when
        if not conv.messages:
            continue
        first = next((m.text for m in conv.messages if m.role == "user"), conv.messages[0].text)
        title = " ".join(first.splitlines()[0].split())
        conv.title = title if len(title) <= 100 else title[:97].rstrip() + "..."
        conv.messages.extend(branches)
        conversations.append(finish(conv))
    return conversations
