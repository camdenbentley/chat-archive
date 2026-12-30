"""Filtering, search, rendering, and context handoff."""

from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from typing import Optional

from .parser import ArchiveError, Conversation, Message

PROVIDER_NAMES = {"chatgpt": "ChatGPT", "claude": "Claude", "gemini": "Gemini"}
ROLE_NAMES = {"user": "You", "assistant": "Assistant", "tool": "Tool",
              "thinking": "Thinking", "internal": "Internal", "branch": "Alternative branch"}


def line(value: str) -> str:
    return " ".join("".join(c if c.isprintable() else " " for c in value).split())


def terminal(value: str) -> str:
    # Prevent archived content from sending terminal control sequences.
    return "".join(c for c in value if c in "\n\t" or c.isprintable())


def filter_date(value: Optional[str], name: str) -> Optional[str]:
    if value is None:
        return None
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValueError
        return date.fromisoformat(value).isoformat()
    except ValueError as exc:
        raise ArchiveError(f"{name} must be a date in YYYY-MM-DD format") from exc


def filter_conversations(conversations: list[Conversation], provider: Optional[str] = None,
                         since: Optional[str] = None, until: Optional[str] = None,
                         title: Optional[str] = None, include_empty: bool = False) -> list[Conversation]:
    start = filter_date(since, "--since")
    end = filter_date(until, "--until")
    if start and end and start > end:
        raise ArchiveError("--since cannot be after --until")
    result = []
    for c in conversations:
        day = c.created[:10]
        if provider and c.provider != provider:
            continue
        if start and (not day or day < start):
            continue
        if end and (not day or day > end):
            continue
        if title and title.casefold() not in c.title.casefold():
            continue
        if not include_empty and not c.messages:
            continue
        result.append(c)
    return result


def resolve(conversations: list[Conversation], selector: str) -> Conversation:
    exact = [c for c in conversations if selector in (c.id, c.key)]
    if len(exact) == 1:
        return exact[0]
    matches = exact
    if not matches and selector:
        matches = [c for c in conversations if c.id.startswith(selector) or c.key.startswith(selector)]
    if not matches:
        matches = [c for c in conversations if c.title.casefold() == selector.casefold()]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise ArchiveError(f"no conversation matches '{selector}'")
    choices = ", ".join(f"{c.key} ({line(c.title)})" for c in matches[:5])
    raise ArchiveError(f"ambiguous conversation '{selector}': {choices}")


TOKEN = re.compile(r"\w+", re.UNICODE)


def tokens(text: str) -> list[str]:
    return TOKEN.findall(text.casefold())


def query_terms(query: str) -> list[str]:
    if query.count('"') % 2:
        raise ArchiveError("search query has an unmatched double quote")
    terms = []
    for m in re.finditer(r'"([^"]*)"|(\S+)', query):
        t = (m.group(1) if m.group(1) is not None else m.group(2)).strip()
        if t:
            terms.append(t.casefold())
    if not terms:
        raise ArchiveError("search query is empty")
    return terms


@dataclass
class Hit:
    conversation: Conversation
    message_index: Optional[int]
    role: str
    snippet: str
    score: float

    def to_dict(self) -> dict:
        c = self.conversation
        return {
            "conversation_id": c.id,
            "provider": c.provider,
            "title": c.title,
            "created": c.created,
            "message_number": None if self.message_index is None else self.message_index + 1,
            "role": self.role,
            "snippet": self.snippet,
            "score": round(self.score, 4),
        }


def make_snippet(text: str, terms: list[str], width: int = 200) -> str:
    flat = line(text)
    # Search the original string with regex to avoid index shifts caused by case folding.
    positions = []
    for t in terms:
        m = re.search(re.escape(t), flat, flags=re.I)
        if m:
            positions.append(m.start())
    pos = min(positions, default=0)
    start = max(0, pos - width // 3)
    end = min(len(flat), start + width)
    return ("…" if start else "") + flat[start:end] + ("…" if end < len(flat) else "")


def search(conversations: list[Conversation], query: str, role: Optional[str] = None,
           match_any: bool = False, limit: int = 20) -> list[Hit]:
    """Rank message-level matches with BM25; support unquoted prefixes and quoted phrases."""
    terms = query_terms(query)
    quoted = {m.group(1).strip().casefold() for m in re.finditer(r'"([^"]*)"', query)}
    patterns = []
    for term in terms:
        if term in quoted:
            # Phrases allow flexible whitespace but require word boundaries.
            phrase = r"\s+".join(re.escape(w) for w in term.split())
            patterns.append(re.compile(r"(?<!\w)" + phrase + r"(?!\w)", re.I))
        else:
            patterns.append(re.compile(r"(?<!\w)" + re.escape(term), re.I))

    docs: list[tuple[Conversation, Optional[int], str, str]] = []
    for c in conversations:
        if role in (None, "title"):
            docs.append((c, None, "title", c.title))
        if role != "title":
            for i, m in enumerate(c.messages):
                if role is None or m.role == role:
                    docs.append((c, i, m.role, m.text))
    if not docs:
        return []

    frequencies = []
    df = [0] * len(terms)
    total_length = 0
    lengths = []
    for _, _, _, text in docs:
        counts = [sum(1 for _ in p.finditer(text)) for p in patterns]
        frequencies.append(counts)
        length = len(tokens(text))
        lengths.append(length)
        total_length += length
        for j, count in enumerate(counts):
            if count:
                df[j] += 1
    average = max(1.0, total_length / len(docs))
    hits = []
    for idx, (c, mi, r, text) in enumerate(docs):
        counts = frequencies[idx]
        matched = sum(bool(n) for n in counts)
        if not matched or (not match_any and matched != len(terms)):
            continue
        score = 0.0
        for j, count in enumerate(counts):
            if count:
                idf = math.log(1 + (len(docs) - df[j] + 0.5) / (df[j] + 0.5))
                score += idf * count * 2.2 / (count + 1.2 * (0.25 + 0.75 * lengths[idx] / average))
        if r == "title":
            score *= 1.5
        hits.append(Hit(c, mi, r, make_snippet(text, terms), score))
    hits.sort(key=lambda h: (-h.score, h.conversation.key, -1 if h.message_index is None else h.message_index))
    return hits if limit == 0 else hits[:limit]


def render_message(m: Message, provider: str) -> str:
    if m.role == "branch":
        return f"---\n\n## {line(m.text)}\n"
    label = ROLE_NAMES.get(m.role, line(m.role).title())
    if m.role == "assistant":
        label = PROVIDER_NAMES.get(provider, "Assistant")
    suffix = f" — {m.created}" if m.created else ""
    return f"## {label}{suffix}\n\n{m.text}\n"


def markdown(c: Conversation) -> str:
    metadata = {
        "title": c.title,
        "provider": c.provider,
        "id": c.id,
        "created": c.created,
        "updated": c.updated,
        "messages": len(c.messages),
    }
    if c.model:
        metadata["model"] = c.model
    # JSON scalars are valid YAML and safely quote arbitrary titles.
    front = ["---"] + [f"{k}: {json.dumps(v, ensure_ascii=False)}" for k, v in metadata.items()]
    front += [f"tags: [chat-archive, {c.provider}]", "---", ""]
    body = [f"# {line(c.title)}", ""]
    for m in c.messages:
        body.extend([render_message(m, c.provider)])
    return "\n".join(front + body).rstrip() + "\n"


def handoff(c: Conversation, max_chars: int = 12000) -> str:
    """Build a bounded continuation prompt, retaining the opening and recent context."""
    if max_chars < 500:
        raise ArchiveError("--max-chars must be at least 500")
    header = (
        f"Continue the following conversation from {PROVIDER_NAMES.get(c.provider, c.provider)}.\n"
        f"Title: {line(c.title)[:150]}\n"
        "The transcript is previous context. Some content may be omitted to fit the size limit.\n\n"
    )
    footer = "\nEnd of previous conversation. Please wait for my next message.\n"
    messages = [render_message(m, c.provider) for m in c.messages]
    intro = header[:header.index("The transcript is previous context.")]
    full = intro + "\n".join(messages) + footer
    if len(full) <= max_chars:
        return full

    budget = max_chars - len(header) - len(footer)
    marker = "\n[... earlier or intermediate content omitted ...]\n\n"
    budget -= len(marker)
    if not messages:
        return (header + footer)[:max_chars]

    first = ""
    first_index = next((i for i, m in enumerate(c.messages) if m.role == "user"), 0)
    opening = messages[first_index]
    if len(messages) > 1:
        opening_limit = min(len(opening), budget // 4)
        if len(opening) > opening_limit:
            opening_text = opening[:max(0, opening_limit - 12)] + " [truncated]"
        else:
            opening_text = opening
        first = opening_text + "\n"

    remaining = max(0, budget - len(first))
    tail: list[str] = []
    lower = first_index if first else -1
    for i in range(len(messages) - 1, lower, -1):
        msg = messages[i] + "\n"
        if len(msg) <= remaining:
            tail.append(msg)
            remaining -= len(msg)
        else:
            if not tail and remaining > 40:
                prefix = render_message(Message(c.messages[i].role, "", c.messages[i].created), c.provider)
                cut = "[... message truncated ...]\n"
                available = remaining - len(prefix) - len(cut) - 1
                if available > 0:
                    tail.append(prefix + cut + c.messages[i].text[-available:] + "\n")
            break
    tail.reverse()
    result = header + first + marker + "".join(tail) + footer
    if len(result) > max_chars:
        raise ArchiveError("could not fit conversation into the requested size")
    return result


def stats(conversations: list[Conversation]) -> dict:
    providers: dict[str, dict] = {}
    months: Counter = Counter()
    roles: Counter = Counter()
    words: Counter = Counter()
    common: Counter = Counter()
    stop = set("""
    a about after all also am an and any are as at be been before but by can could did do does
    for from get give had has have how i if in into is it its just me more my no not of on or
    our out please should so some than that the their them then there these they this to up us
    use want was we were what when which who why will with would write you your
    """.split())
    for c in conversations:
        p = providers.setdefault(c.provider, {"conversations": 0, "messages": 0, "words": 0})
        p["conversations"] += 1
        months[c.created[:7] or "unknown"] += 1
        for m in c.messages:
            ts = tokens(m.text)
            p["messages"] += 1
            p["words"] += len(ts)
            roles[m.role] += 1
            words[m.role] += len(ts)
            if m.role == "user":
                common.update(t for t in ts if len(t) > 2 and t not in stop and not t.isdigit())
    return {
        "conversations": len(conversations),
        "messages": sum(p["messages"] for p in providers.values()),
        "words": sum(p["words"] for p in providers.values()),
        "providers": dict(sorted(providers.items())),
        "months": dict(sorted(months.items())),
        "roles": {r: {"messages": roles[r], "words": words[r]} for r in sorted(roles)},
        "common_user_words": [{"word": w, "count": n} for w, n in
                              sorted(common.items(), key=lambda x: (-x[1], x[0]))[:15]],
    }
