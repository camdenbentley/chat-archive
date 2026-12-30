"""Write an incremental, private Markdown archive."""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import tempfile
import unicodedata
from pathlib import Path, PurePosixPath
from urllib.parse import quote
from typing import Optional

from .features import line, markdown
from .parser import ArchiveError, Conversation

MANIFEST = ".chat-archive.json"


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def encode(text: str) -> bytes:
    return text.encode("utf-8", errors="replace")


def filename(c: Conversation) -> str:
    normalized = unicodedata.normalize("NFKC", c.title).lower()
    slug = "".join(ch if ch.isalnum() else "-" for ch in normalized)
    slug = re.sub(r"-+", "-", slug).strip("-")[:60].strip("-") or "untitled"
    ident = digest(encode(c.key))[:16]
    day = c.created[:10] or "undated"
    return f"conversations/{day}-{c.provider}-{slug}-{ident}.md"


def md_escape(s: str) -> str:
    s = html.escape(line(s), quote=False)
    return re.sub(r"([\\\[\]*_])", r"\\\1", s)


def html_viewer(conversations: list[Conversation]) -> str:
    e = lambda s: html.escape(s, quote=True)
    sections = []
    for c in conversations:
        msgs = []
        for m in c.messages:
            label = {"user": "You", "assistant": "Assistant"}.get(m.role, m.role.title())
            msgs.append(f'<div class="message"><strong>{e(label)}</strong>'
                        f'<small>{e(m.created)}</small><pre>{e(m.text)}</pre></div>')
        sections.append(
            f'<details class="chat"><summary>{e(c.title)} '
            f'<small>{e(c.provider)} · {e(c.created[:10])} · {len(c.messages)} messages</small></summary>'
            + "".join(msgs) + "</details>"
        )
    return """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'">
<title>Chat archive</title>
<style>
body{font:16px/1.5 system-ui,sans-serif;max-width:900px;margin:2rem auto;padding:0 1rem;background:#fafafa;color:#222}
input{box-sizing:border-box;width:100%;padding:.75rem;font-size:1rem;margin-bottom:1rem}
.chat{background:white;border:1px solid #ddd;border-radius:8px;padding:.8rem 1rem;margin:.6rem 0}
summary{cursor:pointer;font-weight:600}small{font-weight:400;color:#666;margin-left:.5rem}
.message{border-top:1px solid #eee;margin-top:.8rem;padding-top:.8rem}
pre{white-space:pre-wrap;overflow-wrap:anywhere;font:inherit;margin:.3rem 0 0}
</style></head><body>
<h1>Chat archive</h1>
<p>""" + str(len(conversations)) + """ conversations. Stored locally in this file.</p>
<input id="q" type="search" placeholder="Search all conversations" aria-label="Search all conversations">
""" + "\n".join(sections) + """
<script>
document.getElementById('q').addEventListener('input', function () {
 const terms = this.value.toLowerCase().trim().split(' ').filter(Boolean);
 document.querySelectorAll('.chat').forEach(el => {
   const text = el.textContent.toLowerCase().split(String.fromCharCode(10)).join(' ').split(String.fromCharCode(13)).join(' ').split(String.fromCharCode(9)).join(' ');
   el.hidden = !terms.every(t => text.includes(t));
 });
});
</script></body></html>
"""


def check_target(root: Path, relative: str) -> Path:
    p = PurePosixPath(relative)
    if p.is_absolute() or ".." in p.parts or not p.parts or "\\" in relative:
        raise ArchiveError(f"unsafe path in archive manifest: {relative}")
    allowed = relative in ("index.md", "viewer.html", "conversations.jsonl", MANIFEST) or (
        len(p.parts) == 2 and p.parts[0] == "conversations" and p.name.endswith(".md")
    )
    if not allowed:
        raise ArchiveError(f"unexpected path in archive manifest: {relative}")
    current = root
    for part in p.parts:
        current = current / part
        if current.is_symlink():
            raise ArchiveError(f"{current}: refusing to follow a symbolic link")
    return current


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(prefix=".chat-archive-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def export(conversations: list[Conversation], output: str, formats: Optional[list[str]] = None,
           force: bool = False, prune: bool = False, dry_run: bool = False,
           inputs: Optional[list[str]] = None) -> dict:
    formats = formats or ["markdown"]
    root = Path(output).expanduser()
    if root.is_symlink():
        raise ArchiveError(f"{root}: output directory is a symbolic link")
    if root.exists() and not root.is_dir():
        raise ArchiveError(f"{root}: output path is not a directory")
    root = root.resolve()

    manifest_path = check_target(root, MANIFEST)
    previous: dict[str, str] = {}
    if manifest_path.exists():
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("files"), dict):
                raise ValueError("unsupported manifest")
            previous = data["files"]
            for rel, h in previous.items():
                if not isinstance(rel, str) or not isinstance(h, str) or rel == MANIFEST:
                    raise ValueError("invalid manifest entry")
                check_target(root, rel)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise ArchiveError(f"{manifest_path}: invalid manifest: {exc}") from exc

    files: dict[str, bytes] = {}
    if "markdown" in formats:
        index = ["# Chat archive", "", f"{len(conversations)} conversation(s).", ""]
        for c in conversations:
            name = filename(c)
            files[name] = encode(markdown(c))
            index.append(f"- {md_escape(c.title)} — {c.provider}, {c.created[:10] or 'undated'} "
                         f"([open]({quote(name)}))")
        files["index.md"] = encode("\n".join(index) + "\n")
    if "html" in formats:
        files["viewer.html"] = encode(html_viewer(conversations))
    if "jsonl" in formats:
        files["conversations.jsonl"] = encode(
            "".join(json.dumps(c.to_dict(), ensure_ascii=False) + "\n" for c in conversations)
        )

    protected = {Path(p).expanduser().resolve() for p in inputs or []}

    writes: list[str] = []
    unchanged: list[str] = []
    conflicts: list[str] = []
    deletes: list[str] = []

    def protected_target(target: Path) -> bool:
        for src in protected:
            if target == src:
                return True
            # Only individual input files need protection; input directories may
            # legitimately be parents, but never overwrite a source file inside them.
        return False

    for rel, content in files.items():
        target = check_target(root, rel)
        if target.resolve() in protected:
            raise ArchiveError(f"{target}: refusing to overwrite an input file")
        if target.exists():
            if not target.is_file():
                raise ArchiveError(f"{target}: expected a file")
            current = target.read_bytes()
            if current == content:
                unchanged.append(rel)
                continue
            if rel not in previous or digest(current) != previous[rel]:
                conflicts.append(rel)
        writes.append(rel)

    stale = sorted(set(previous) - set(files))
    retained = []
    for rel in stale:
        target = check_target(root, rel)
        if prune:
            if target.exists():
                if target.resolve() in protected:
                    raise ArchiveError(f"{target}: refusing to delete an input file")
                if not target.is_file():
                    raise ArchiveError(f"{target}: expected a file")
                if digest(target.read_bytes()) != previous[rel]:
                    conflicts.append(rel)
                deletes.append(rel)
        elif target.exists():
            retained.append(rel)

    if conflicts and not force:
        listing = ", ".join(sorted(set(conflicts))[:5])
        raise ArchiveError(
            f"refusing to overwrite or delete existing/modified files: {listing}. "
            "Choose another output directory or use --force."
        )

    result = {
        "conversations": len(conversations),
        "written": len(writes),
        "unchanged": len(unchanged),
        "deleted": len(deletes),
        "retained": len(retained),
        "dry_run": dry_run,
    }
    if dry_run:
        return result

    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    for rel in writes:
        atomic_write(check_target(root, rel), files[rel])
    for rel in deletes:
        check_target(root, rel).unlink()
    next_manifest = {rel: digest(content) for rel, content in files.items()}
    for rel in retained:
        next_manifest[rel] = previous[rel]
    atomic_write(manifest_path, encode(json.dumps(
        {"version": 1, "files": dict(sorted(next_manifest.items()))}, indent=2
    ) + "\n"))
    return result
