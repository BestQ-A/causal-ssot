"""Single Lexicon: one glossary.json drives every banned-alias check (UI verifier, `check`, tests).

Supported glossary formats (JSON):
  * compact array form: [{"termId", "canonicalZh", "bannedAliases": [...]}, ...]
  * object form: {"terms": [{"term_id"|"termId", "canonical"|"canonicalZh", "banned_aliases"|"bannedAliases"}]}

Projects point `.causal-ssot.json` -> `"glossary": "path/to/glossary.json"`; otherwise the packaged
`default_glossary.json` is used. Never copy banned-term lists into individual scripts or tests —
load them from here.
"""

from __future__ import annotations

from dataclasses import dataclass
from html.parser import HTMLParser
import json
from pathlib import Path
import re
from typing import Any, Iterable, Sequence

DEFAULT_GLOSSARY_PATH = Path(__file__).with_name("default_glossary.json")

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_ALNUM_RE = re.compile(r"[A-Za-z0-9]")
_ASCII_WORD_RE = re.compile(r"[A-Za-z0-9_]")
_SKIP_TAGS = frozenset({"script", "style", "noscript", "template"})
_BLOCK_TAGS = frozenset(
    {
        "address", "article", "aside", "blockquote", "br", "caption", "dd", "details", "div", "dl",
        "dt", "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6", "header",
        "hr", "li", "main", "nav", "ol", "p", "pre", "section", "summary", "table", "tbody", "td",
        "tfoot", "th", "thead", "title", "tr", "ul",
    }
)


@dataclass(frozen=True)
class LexiconEntry:
    alias: str
    canonical: str
    term_id: str
    pattern: re.Pattern[str]


def _is_scannable_alias(alias: str) -> bool:
    """Keep multi-char prose aliases; ignore 1-2 char math symbols that would false-positive everywhere."""
    cleaned = alias.strip()
    if not cleaned:
        return False
    if _CJK_RE.search(cleaned):
        return len(cleaned) >= 2
    return len(cleaned) >= 3 and len(_ALNUM_RE.findall(cleaned)) >= 2


def _compile_alias(alias: str) -> re.Pattern[str]:
    if _CJK_RE.search(alias):
        return re.compile(re.escape(alias))
    left = r"(?<![A-Za-z0-9_])" if _ASCII_WORD_RE.fullmatch(alias[0]) else ""
    right = r"(?![A-Za-z0-9_])" if _ASCII_WORD_RE.fullmatch(alias[-1]) else ""
    return re.compile(f"{left}{re.escape(alias)}{right}")


class Lexicon:
    """Loaded glossary with banned-alias scanners."""

    def __init__(self, entries: Sequence[LexiconEntry], source: Path) -> None:
        self.entries = tuple(entries)
        self.source = source

    @property
    def banned_terms(self) -> list[str]:
        return [e.alias for e in self.entries]

    def find_banned(self, text: str) -> list[dict[str, Any]]:
        hits: list[dict[str, Any]] = []
        for line_no, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            for e in self.entries:
                if e.pattern.search(line):
                    hits.append(
                        {"term": e.alias, "canonical": e.canonical, "termId": e.term_id, "line": line_no, "snippet": line.strip()[:120]}
                    )
        return hits

    def scan_html(self, html_text: str) -> list[dict[str, Any]]:
        """Scan only the visible prose of an HTML document (comments, scripts, styles, tags removed)."""
        return self.find_banned(visible_prose(html_text))

    def scan_files(self, paths: Iterable[Path], *, root: Path) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for p in paths:
            if not p.is_file():
                continue
            text = p.read_text(encoding="utf-8", errors="replace")
            hits = self.scan_html(text) if p.suffix.lower() in (".html", ".htm") else self.find_banned(text)
            try:
                rel = p.resolve().relative_to(root.resolve()).as_posix()
            except ValueError:
                rel = p.as_posix()
            out.extend({**h, "file": rel} for h in hits)
        return out


class _VisibleProseParser(HTMLParser):
    """Stdlib HTMLParser extracting visible prose while skipping script/style/comments without splitting inline tags."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in _SKIP_TAGS:
            self._skip_depth += 1
        elif self._skip_depth == 0 and t in _BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
        elif self._skip_depth == 0 and t in _BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._skip_depth == 0 and tag.lower() in _BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._chunks.append(data)

    def handle_comment(self, data: str) -> None:
        if self._skip_depth == 0 and "\n" in data:
            self._chunks.append("\n" * data.count("\n"))


def visible_prose(html_text: str) -> str:
    parser = _VisibleProseParser()
    parser.feed(html_text)
    parser.close()
    return "".join(parser._chunks)


def load_lexicon(path: Path | str | None = None) -> Lexicon:
    """Load the project glossary (or the packaged default) into a Lexicon."""
    src = Path(path) if path else DEFAULT_GLOSSARY_PATH
    if not src.is_file():
        raise FileNotFoundError(f"Glossary file not found: {src}")
    raw = json.loads(src.read_text(encoding="utf-8"))
    items = raw.get("terms") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise ValueError(f"Glossary {src} must be a JSON array or an object with a 'terms' array")
    seen: dict[str, LexiconEntry] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        term_id = str(item.get("termId") or item.get("term_id") or "")
        canonical = str(item.get("canonicalZh") or item.get("canonical") or "")
        aliases = item.get("bannedAliases") or item.get("banned_aliases") or []
        if not isinstance(aliases, list):
            raise ValueError(f"Glossary term {term_id!r} has non-list banned aliases")
        for a in aliases:
            alias = str(a).strip()
            if _is_scannable_alias(alias) and alias not in seen:
                seen[alias] = LexiconEntry(alias, canonical, term_id, _compile_alias(alias))
    return Lexicon([seen[k] for k in sorted(seen)], src)
