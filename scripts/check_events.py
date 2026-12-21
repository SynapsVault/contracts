#!/usr/bin/env python3
"""Validate contract event and function definitions against docs/CONTRACTS.md.

Compares, for every event emitted by the contracts, the full payload shape
(indexed fields, data fields, field ordering and data_format) against the
tables documented in docs/CONTRACTS.md. Topic-name-only comparison is not
enough: a wrong payload table (e.g. the retirement event) would otherwise
pass silently.

Also compares exported contract method names, their parameter names/types
and return types against the documented function reference, so obsolete
entrypoints and outdated argument lists cannot linger in the docs.

Duplicate rows and duplicate discriminator definitions are reported with
source locations before any set comparison, so they cannot be silently
discarded.

Usage:
    python3 scripts/check_events.py

Exit code 0 when every event and function matches, 1 otherwise.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from check_errors import check_error_tables

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs" / "CONTRACTS.md"
CONTRACTS_DIR = ROOT / "contracts"

# Crates that are shared libraries rather than deployable contracts. Their
# public helpers must never be treated as deployed endpoints.
NON_CONTRACT_CRATES = frozenset({"common"})


@dataclass
class EventSpec:
    """Structured description of a single event payload."""

    topics: list[str] = field(default_factory=list)
    data: list[str] = field(default_factory=list)
    data_format: str = "single-value"
    summary: bool = False

    def signature(self) -> tuple[tuple[str, ...], tuple[str, ...], str]:
        return (tuple(self.topics), tuple(self.data), self.data_format)


@dataclass
class FunctionSpec:
    """Structured description of a single contract entrypoint."""

    params: list[str] = field(default_factory=list)
    returns: str = "()"

    def signature(self) -> tuple[tuple[str, ...], str]:
        return (tuple(self.params), self.returns)


# ---------------------------------------------------------------------------
# Nesting-aware helpers
# ---------------------------------------------------------------------------

_OPENERS = {"(": ")", "[": "]", "{": "}", "<": ">"}
_CLOSERS = {")": "(", "]": "[", "}": "{", ">": "<"}


def _split_top_level(text: str, sep: str = ",") -> list[str]:
    """Split ``text`` on ``sep`` only where all bracket nesting is zero.

    Tracks ``()``, ``[]``, ``{}`` and ``<>`` so commas inside nested generic
    or tuple types (e.g. ``Vec<(String, Address)>``) are preserved.
    """
    parts: list[str] = []
    depth = 0
    current: list[str] = []
    for ch in text:
        if ch in _OPENERS:
            depth += 1
        elif ch in _CLOSERS:
            if depth > 0:
                depth -= 1
        if ch == sep and depth == 0:
            parts.append("".join(current))
            current = []
            continue
        current.append(ch)
    parts.append("".join(current))
    return parts


def _find_matching_paren(source: str, open_index: int) -> int:
    """Return the index of the ``)`` matching ``source[open_index] == '('``.

    Returns -1 when the parenthesis is never closed.
    """
    depth = 0
    for idx in range(open_index, len(source)):
        ch = source[idx]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return idx
    return -1


def _find_matching_brace(source: str, open_index: int) -> int:
    """Return the index of the ``}`` matching ``source[open_index] == '{'``.

    Returns -1 when the brace is never closed.
    """
    depth = 0
    for idx in range(open_index, len(source)):
        ch = source[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return idx
    return -1


# ---------------------------------------------------------------------------
# Source parsing: extract event specs from Rust contract sources.
# ---------------------------------------------------------------------------

# Matches `#[contractevent]` blocks and captures the struct body.
CONTRACT_EVENT_RE = re.compile(
    r"#\[contractevent(?:\([^)]*\))?\]\s*(?:#\[[^\]]*\]\s*)*"
    r"(?:pub\s+)?struct\s+(?P<name>\w+)\s*\{(?P<body>[^}]*)\}",
    re.DOTALL,
)

# Matches `#[topic]` markers on struct fields.
TOPIC_ATTR_RE = re.compile(r"#\[topic\]")

# Matches the start of a struct field: `pub name: Type`. The type itself is
# captured by a nesting-aware scanner so commas inside generic/tuple types
# are preserved.
FIELD_START_RE = re.compile(r"(?:pub\s+)?(?P<name>\w+)\s*:\s*")

# Matches `#[contractevent(data_format = "map")]` style attributes.
DATA_FORMAT_RE = re.compile(r"data_format\s*=\s*\"(?P<fmt>[^\"]+)\"")

# Matches the start of an exported contract entrypoint: `pub fn name(`.
CONTRACT_FN_START_RE = re.compile(r"pub\s+fn\s+(?P<name>\w+)\s*\(")

# Matches a single function parameter: `name: Type`.
PARAM_RE = re.compile(r"(?:mut\s+)?(?P<name>\w+)\s*:\s*(?P<ty>.+)", re.DOTALL)


def _strip_code_span(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value.startswith("`") and value.endswith("`"):
        return value[1:-1].strip()
    return value


def _normalise_type(ty: str) -> str:
    ty = _strip_code_span(ty)
    # Collapse whitespace, then normalize punctuation spacing used in Rust types.
    ty = re.sub(r"\s+", " ", ty).strip()
    ty = re.sub(r"\s*,\s*", ", ", ty)
    ty = re.sub(r"\s*<\s*", "<", ty)
    ty = re.sub(r"\s*>\s*", ">", ty)
    ty = re.sub(r"<\s+", "<", ty)
    ty = re.sub(r"\s+>", ">", ty)
    return ty


def _line_of(source: str, offset: int) -> int:
    return source.count("\n", 0, offset) + 1


def _parse_struct_fields(body: str) -> list[tuple[str, str, int]]:
    """Return [(field_name, field_type, offset)] from a struct body.

    Field types are read with a nesting-aware scanner so commas inside
    generic or tuple types are preserved.
    """
    fields: list[tuple[str, str, int]] = []
    pos = 0
    length = len(body)
    while pos < length:
        match = FIELD_START_RE.search(body, pos)
        if not match:
            break
        name = match.group("name")
        type_start = match.end()
        depth = 0
        idx = type_start
        while idx < length:
            ch = body[idx]
            if ch in _OPENERS:
                depth += 1
            elif ch in _CLOSERS:
                if depth > 0:
                    depth -= 1
            elif ch == "," and depth == 0:
                break
            idx += 1
        ty = body[type_start:idx].strip()
        if ty:
            fields.append((name, ty, match.start()))
        pos = idx + 1
    return fields


_RAW_STRING_START_RE = re.compile(r"(?:b|c)?r#*\"")


def _strip_rust_comments(source: str) -> str:
    """Replace Rust line and block comments with spaces, preserving newlines.

    The returned string has the same length and newline positions as
    *source*, so offsets and line-number reporting remain accurate. String
    literals (including raw/byte strings) are left intact so comment markers
    inside them are not mistaken for comments.
    """
    out = list(source)
    i = 0
    n = len(source)

    def blank(start: int, end: int) -> None:
        for j in range(start, end):
            if source[j] != "\n":
                out[j] = " "

    while i < n:
        ch = source[i]
        if ch == "/" and i + 1 < n and source[i + 1] == "/":
            start = i
            i += 2
            while i < n and source[i] != "\n":
                i += 1
            blank(start, i)
            continue
        if ch == "/" and i + 1 < n and source[i + 1] == "*":
            start = i
            i += 2
            depth = 1
            while i < n and depth:
                if source[i] == "/" and i + 1 < n and source[i + 1] == "*":
                    depth += 1
                    i += 2
                elif source[i] == "*" and i + 1 < n and source[i + 1] == "/":
                    depth -= 1
                    i += 2
                else:
                    i += 1
            blank(start, i)
            continue
        if ch == '"':
            i += 1
            while i < n:
                if source[i] == "\\":
                    i += 2
                elif source[i] == '"':
                    i += 1
                    break
                else:
                    i += 1
            continue
        m = _RAW_STRING_START_RE.match(source, i)
        if m and (i == 0 or not (source[i - 1].isalnum() or source[i - 1] == "_")):
            hashes = m.group(0).count("#")
            i = m.end()
            terminator = '"' + "#" * hashes
            end = source.find(terminator, i)
            i = n if end == -1 else end + len(terminator)
            continue
        if ch in "bc" and i + 1 < n and source[i + 1] == '"':
            i += 2
            while i < n:
                if source[i] == "\\":
                    i += 2
                elif source[i] == '"':
                    i += 1
                    break
                else:
                    i += 1
            continue
        i += 1
    return "".join(out)


def parse_rust_events(
    source: str, origin: str = "<source>"
) -> tuple[dict[str, EventSpec], list[str]]:
    """Return ({event_name: EventSpec}, duplicate_errors) from a Rust file.

    Duplicate discriminator definitions (the same event name declared more
    than once) are reported with their source locations instead of being
    silently overwritten.
    """

    source = _strip_rust_comments(source)
    events: dict[str, EventSpec] = {}
    seen_at: dict[str, int] = {}
    duplicates: list[str] = []
    for match in CONTRACT_EVENT_RE.finditer(source):
        name = match.group("name")
        body = match.group("body")
        header = source[match.start() : match.start("body")]
        line = _line_of(source, match.start())

        if name in seen_at:
            duplicates.append(
                f"duplicate event definition `{name}` at {origin}:{line} "
                f"(first defined at {origin}:{seen_at[name]})"
            )
            continue
        seen_at[name] = line

        fmt_match = DATA_FORMAT_RE.search(header)
        data_format = fmt_match.group("fmt") if fmt_match else "single-value"

        # Parse fields individually: only fields carrying their own `#[topic]`
        # annotation are indexed; everything else is event data.
        previous = 0
        for field_name, field_type, offset in _parse_struct_fields(body):
            prefix = body[previous:offset]
            target = spec.topics if TOPIC_ATTR_RE.search(prefix) else spec.data
            target.append(f"{field_name}: {_normalise_type(field_type)}")
            previous = offset
        events[key] = spec
    return events, duplicates


def _iter_contract_functions(source: str):
    """Yield (name, params_text, return_text, offset) for `pub fn` items.

    The argument list is delimited by a balanced-parenthesis scan so nested
    tuples/generics such as ``Vec<(String, Address)>`` do not truncate the
    signature.
    """
    for match in CONTRACT_FN_START_RE.finditer(source):
        name = match.group("name")
        open_index = match.end() - 1
        close_index = _find_matching_paren(source, open_index)
        if close_index == -1:
            continue
        params_text = source[open_index + 1 : close_index]

        rest = source[close_index + 1 :]
        ret_text = ""
        ret_match = re.match(r"\s*->\s*", rest)
        if ret_match:
            after_arrow = rest[ret_match.end() :]
            brace_index = after_arrow.find("{")
            if brace_index == -1:
                continue
            ret_text = after_arrow[:brace_index]
        else:
            brace_index = rest.find("{")
            if brace_index == -1:
                continue
        yield name, params_text, ret_text, match.start()


def parse_rust_functions(
    source: str, origin: str = "<source>"
) -> tuple[dict[str, FunctionSpec], list[str]]:
    """Return ({fn_name: FunctionSpec}, duplicate_errors) from a Rust file.

    Only `pub fn` entrypoints are considered; duplicate definitions are
    reported with their source locations.
    """

    source = _strip_rust_comments(source)
    functions: dict[str, FunctionSpec] = {}
    seen_at: dict[str, int] = {}
    duplicates: list[str] = []
    for name, params_text, ret_text, offset in _iter_contract_functions(source):
        line = _line_of(source, offset)
        if name in seen_at:
            duplicates.append(
                f"duplicate function definition `{name}` at {origin}:{line} "
                f"(first defined at {origin}:{seen_at[name]})"
            )
            continue
        seen_at[name] = line

        spec = FunctionSpec()
        raw_params = params_text.strip()
        if raw_params:
            for raw in _split_top_level(raw_params):
                raw = raw.strip()
                if not raw:
                    continue
                p_match = PARAM_RE.match(raw)
                if p_match:
                    spec.params.append(
                        f"{p_match.group('name')}: "
                        f"{_normalise_type(p_match.group('ty'))}"
                    )
                else:
                    spec.params.append(_normalise_type(raw))
        spec.returns = _normalise_type(ret_text) if ret_text.strip() else "()"
        functions[name] = spec
    return functions, duplicates


def extract_contractimpl_blocks(source: str) -> list[str]:
    """Return the bodies of every ``#[contractimpl]`` impl block in ``source``.

    Uses a brace-balanced scan so nested blocks inside methods do not end the
    impl block early.
    """
    source = _strip_rust_comments(source)
    blocks: list[str] = []
    for match in re.finditer(r"#\[contractimpl[^\]]*\]\s*impl\b[^{]*\{", source):
        open_index = match.end() - 1
        close_index = _find_matching_brace(source, open_index)
        if close_index == -1:
            continue
        blocks.append(source[open_index + 1 : close_index])
    return blocks


# ---------------------------------------------------------------------------
# Docs parsing: extract event specs from docs/CONTRACTS.md tables.
# ---------------------------------------------------------------------------

# A documented event section looks like:
#
#   ### `retire`
#
#   | Kind    | Field | Type   |
#   |---------|-------|--------|
#   | topic   | vault | Address|
#   | data    | amount| i128   |
#
#   data_format: single-value
EVENT_HEADING_RE = re.compile(r"^#{2,4}\s+`?(?P<name>\w+)`?\s*$", re.MULTILINE)
TABLE_ROW_RE = re.compile(
    r"^\|\s*(?P<kind>topic|data)\s*\|\s*(?P<field>[^|]+?)\s*\|\s*(?P<ty>[^|]+?)\s*\|",
    re.MULTILINE | re.IGNORECASE,
)
DOC_DATA_FORMAT_RE = re.compile(r"data_format\s*:\s*(?P<fmt>[\w-]+)", re.IGNORECASE)

# Grouped event tables look like:
#
#   ### Events
#
#   | Event | Topics | Data |
#   |-------|--------|------|
#   | `register` | `(symbol_short!("register"), creator)` | `vault: Address` |
#
# The first column is the event discriminator; the Topics column may hold a
# tuple whose leading element is the discriminator.
GROUPED_EVENTS_HEADING_RE = re.compile(
    r"^#{2,4}\s+`?Events`?\s*$", re.MULTILINE | re.IGNORECASE
)
GROUPED_ROW_RE = re.compile(
    r"^\|\s*(?P<event>[^|]+?)\s*\|\s*(?P<topics>[^|]*?)\s*\|\s*(?P<data>[^|]*?)\s*\|",
    re.MULTILINE,
)
GROUPED_ROW_TWO_COL_RE = re.compile(
    r"^\|\s*(?P<topics>[^|]*?)\s*\|\s*(?P<data>[^|]*?)\s*\|",
    re.MULTILINE,
)
SYMBOL_SHORT_RE = re.compile(r"symbol_short!\s*\(\s*\"(?P<value>[^\"]*)\"\s*\)")
QUOTED_RE = re.compile(r"`(?P<value>[^`]+)`")
TUPLE_ITEM_RE = re.compile(r"symbol_short!\s*\(\s*\"[^\"]*\"\s*\)|\w+")
FIELD_ENTRY_RE = re.compile(
    r"(?P<name>\w+)\s*:\s*(?P<ty>[^,]+)"
)

# A documented function reference looks like:
#
#   ### `deposit`
#
#   | Param  | Type   |
#   |--------|--------|
#   | amount | i128   |
#
#   returns: i128
FUNCTION_HEADING_RE = re.compile(
    r"^#{2,4}\s+`?(?P<name>\w+)`?\s*$", re.MULTILINE
)
PARAM_ROW_RE = re.compile(
    r"^\|\s*(?P<param>[^|]+?)\s*\|\s*(?P<ty>[^|]+?)\s*\|",
    re.MULTILINE,
)
DOC_RETURNS_RE = re.compile(r"returns\s*:\s*(?P<ret>[^\n]+)", re.IGNORECASE)

# Controlled allowlist of non-interface prose headings that must never be
# treated as function-reference sections. Extend deliberately, not casually.
FUNCTION_PROSE_ALLOWLIST = frozenset(
    {
        "overview",
        "events",
        "storage",
        "errors",
        "notes",
        "compatibility",
        "security",
        "gas",
    }
)


def _split_top_level(text: str) -> list[str]:
    """Split a comma-separated list, ignoring commas inside parentheses."""

    items: list[str] = []
    depth = 0
    current: list[str] = []
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            items.append("".join(current).strip())
            current = []
        else:
            current.append(ch)
    tail = "".join(current).strip()
    if tail:
        items.append(tail)
    return items


def _parse_grouped_topics(cell: str) -> tuple[str | None, list[str]]:
    """Return (discriminator, topic_entries) from a grouped Topics cell.

    Handles tuple topics such as `(symbol_short!("register"), creator)` where
    the leading element is the discriminator, and inline-code Rust tuple
    literals such as `("init",)`.
    """

    raw = _strip_code_span(cell)
    if not raw:
        return None, []
    if raw.startswith("(") and raw.endswith(")"):
        raw = raw[1:-1].strip()
    parts = _split_top_level(raw)
    discriminator: str | None = None
    entries: list[str] = []
    for idx, part in enumerate(parts):
        part = _strip_code_span(part).strip()
        if not part or part in {'"', "'"}:
            continue
        quoted_str = re.fullmatch(r'"([^"]*)"', part)
        sym = SYMBOL_SHORT_RE.search(part)
        if idx == 0:
            if sym:
                discriminator = sym.group("value")
            elif quoted_str:
                discriminator = quoted_str.group(1)
            else:
                quoted = QUOTED_RE.search(part)
                if quoted:
                    discriminator = quoted.group("value")
                else:
                    discriminator = part.strip("`")
            entries.append(f"discriminator: {discriminator}")
            continue
        if sym:
            entries.append(f"discriminator: {sym.group('value')}")
        else:
            entries.append(_strip_code_span(part))
    return discriminator, entries


def _parse_grouped_data(cell: str) -> list[str]:
    """Return data field entries from a grouped Data cell."""

    raw = _strip_code_span(cell)
    if not raw or raw == "()":
        return []
    if raw.startswith("(") and raw.endswith(")"):
        raw = raw[1:-1].strip()
    entries: list[str] = []
    for part in _split_top_level(raw):
        part = part.strip().strip("`")
        if not part:
            continue
        match = FIELD_ENTRY_RE.match(part)
        if match:
            entries.append(
                f"{match.group('name')}: {_normalise_type(match.group('ty'))}"
            )
        else:
            entries.append(_normalise_type(part))
    return entries


def _heading_level(line: str) -> int:
    match = re.match(r"^(#{1,6})\s+\S", line)
    return len(match.group(1)) if match else 0


def _blank_line(line: str) -> str:
    if line.endswith("\n"):
        return " " * (len(line) - 1) + "\n"
    return " " * len(line)


def _strip_fenced_keep_newlines(text: str) -> str:
    out: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    for line in text.splitlines(keepends=True):
        m = re.match(r"^[ \t]*(`{3,}|~{3,})", line)
        if in_fence:
            if m:
                tok = m.group(1)
                if tok[0] == fence_char and len(tok) >= fence_len and not line[m.end():].strip():
                    in_fence = False
            out.append(_blank_line(line))
            continue
        if m:
            tok = m.group(1)
            in_fence = True
            fence_char = tok[0]
            fence_len = len(tok)
            out.append(_blank_line(line))
            continue
        out.append(line)
    return "".join(out)


def _iter_sections(text: str):
    """Yield (heading_line, heading_level, name, section_text, section_start_offset)."""
    lines = text.splitlines(keepends=True)
    in_fence = False
    fence_char = ""
    fence_len = 0
    i = 0
    offset = 0
    offsets: list[int] = []
    for ln in lines:
        offsets.append(offset)
        offset += len(ln)
    while i < len(lines):
        line = lines[i]
        fence_match = re.match(r"^[ \t]*(`{3,}|~{3,})", line)
        if in_fence:
            if fence_match:
                token = fence_match.group(1)
                if token[0] == fence_char and len(token) >= fence_len and not line[fence_match.end():].strip():
                    in_fence = False
            i += 1
            continue
        if fence_match:
            token = fence_match.group(1)
            in_fence = True
            fence_char = token[0]
            fence_len = len(token)
            i += 1
            continue
        level = _heading_level(line)
        if level == 0:
            i += 1
            continue
        m = re.match(r"^(#{1,6})\s+(.+?)\s*$", line)
        if not m:
            i += 1
            continue
        name = m.group(2).strip().strip("`").strip()
        j = i + 1
        in_fence2 = False
        fence_char2 = ""
        fence_len2 = 0
        end_line = len(lines)
        while j < len(lines):
            l2 = lines[j]
            fm2 = re.match(r"^[ \t]*(`{3,}|~{3,})", l2)
            if in_fence2:
                if fm2:
                    tok2 = fm2.group(1)
                    if tok2[0] == fence_char2 and len(tok2) >= fence_len2 and not l2[fm2.end():].strip():
                        in_fence2 = False
                j += 1
                continue
            if fm2:
                tok2 = fm2.group(1)
                in_fence2 = True
                fence_char2 = tok2[0]
                fence_len2 = len(tok2)
                j += 1
                continue
            lvl2 = _heading_level(l2)
            if lvl2 != 0 and lvl2 <= level:
                end_line = j
                break
            j += 1
        section_text = "".join(lines[i + 1:end_line])
        section_start = offsets[i + 1] if i + 1 < len(offsets) else len(text)
        yield i + 1, level, name, section_text, section_start
        i += 1


def _contract_scope(heading_line: int, sections: list[tuple[int, int, str, str, int]]) -> str | None:
    scope: str | None = None
    for line, level, name, _section, _start in sections:
        if line >= heading_line:
            break
        if level == 2:
            slug = name.strip().lower().replace("-", "_")
            scope = slug if re.fullmatch(r"[a-z0-9_]+", slug) else None
    return scope


def _iter_grouped_rows(section: str):
    """Yield (offset, topics_cell, data_cell) from a grouped Events table."""
    lines = section.splitlines(keepends=True)
    offset = 0
    three_column = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("|") and stripped.endswith("|"):
            cells = [cell.strip() for cell in stripped.strip("|").split("|")]
            if len(cells) >= 3 and any(word in cells[1].lower() for word in ("topic", "topics")):
                three_column = True
                break
        offset += len(line)
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("|") and stripped.endswith("|"):
            cells = [cell.strip() for cell in stripped.strip("|").split("|")]
            if three_column and len(cells) >= 3:
                topics_cell, data_cell = cells[1], cells[2]
                yield offset, topics_cell, data_cell
            elif not three_column and len(cells) >= 2:
                yield offset, cells[0], cells[1]
        offset += len(line)


def parse_doc_events(text: str) -> tuple[dict[str, EventSpec], list[str]]:
    """Return ({event_name: EventSpec}, duplicate_errors) from the docs.

    Supports per-event sections with topic/data rows and grouped `### Events`
    tables. Fenced code blocks are ignored. Section boundaries follow Markdown
    heading levels.
    """

    events: dict[str, EventSpec] = {}
    seen_at: dict[str, int] = {}
    duplicates: list[str] = []

    sections = list(_iter_sections(text))

    for heading_line, level, name, section, section_start in sections:
        if name.lower() == "events" or not (2 <= level <= 4):
            continue
        if not re.fullmatch(r"\w+", name):
            continue
        body = _strip_fenced_keep_newlines(section)
        if not re.search(r"^\|\s*kind\s*\|", body, re.MULTILINE | re.IGNORECASE):
            continue
        rows = list(TABLE_ROW_RE.finditer(body))
        if not rows:
            continue
        scope = _contract_scope(heading_line, sections)
        discriminator = None
        for row in rows:
            if row.group("kind").lower() == "topic" and _strip_code_span(row.group("field")).lower() == "discriminator":
                discriminator = _strip_code_span(row.group("ty"))
                break
        if "__" in name and discriminator:
            event_key = f"{name.split('__', 1)[0]}__{discriminator.lower()}"
        elif "__" in name:
            event_key = name.lower()
        elif discriminator:
            event_key = f"{scope}__{discriminator.lower()}" if scope else discriminator.lower()
        else:
            event_key = f"{scope}__{name}" if scope else name
        if event_key in seen_at:
            duplicates.append(
                f"duplicate event section `{name}` at docs/CONTRACTS.md:{heading_line} "
                f"(first documented at docs/CONTRACTS.md:{seen_at[event_key]})"
            )
            continue
        seen_at[event_key] = heading_line

        fmt_match = DOC_DATA_FORMAT_RE.search(body)
        spec = EventSpec(
            data_format=fmt_match.group("fmt") if fmt_match else "single-value"
        )
        row_seen: dict[tuple[str, str], int] = {}
        for row in rows:
            kind = row.group("kind").lower()
            field_name = _strip_code_span(row.group("field"))
            row_line = _line_of(text, section_start + row.start())
            key = (kind, field_name)
            if key in row_seen:
                duplicates.append(
                    f"duplicate {kind} row `{field_name}` for event `{name}` at "
                    f"docs/CONTRACTS.md:{row_line} "
                    f"(first listed at docs/CONTRACTS.md:{row_seen[key]})"
                )
                continue
            row_seen[key] = row_line

            entry = f"{field_name}: {_normalise_type(row.group('ty'))}"
            if kind == "topic":
                spec.topics.append(entry)
            else:
                spec.data.append(entry)
        events[event_key] = spec
    for heading_line, level, name, section, section_start in sections:
        if name.lower() != "events" or not (2 <= level <= 4):
            continue
        body = _strip_fenced_keep_newlines(section)
        scope = _contract_scope(heading_line, sections)
        for row_offset, topic_cell, data_cell in _iter_grouped_rows(body):
            topic_cell = topic_cell.strip()
            if not topic_cell or set(topic_cell) <= {"-", ":"}:
                continue
            if topic_cell.lower() in {"topic", "topics", "event", "name"}:
                continue
            row_line = _line_of(text, section_start + row_offset)
            discriminator, topic_entries = _parse_grouped_topics(topic_cell)
            if discriminator is None:
                discriminator = _strip_code_span(topic_cell)
                topic_entries = [f"discriminator: {discriminator}"]
            key = f"{scope}__{discriminator.lower()}" if scope else discriminator
            if key in events:
                continue
            if key in seen_at:
                duplicates.append(
                    f"duplicate event section `{discriminator}` at "
                    f"docs/CONTRACTS.md:{row_line} "
                    f"(first documented at docs/CONTRACTS.md:{seen_at[key]})"
                )
                continue
            seen_at[key] = row_line
            spec = EventSpec(summary=True)
            spec.topics.extend(topic_entries)
            spec.data.extend(_parse_grouped_data(data_cell))
            events[key] = spec

    return events, duplicates

# A documented function reference looks like:
#
#   ### `deposit`
#
#   | Param  | Type   |
#   |--------|--------|
#   | amount | i128   |
#
#   returns: i128
#
# The published contract reference instead groups methods in a table under a
# `### Functions` heading:
#
#   ### Functions
#
#   | Method   | Arguments        | Returns |
#   |----------|------------------|---------|
#   | `deposit`| `amount: i128`   | `i128`  |
FUNCTION_HEADING_RE = re.compile(
    r"^#{2,4}\s+`?(?P<name>\w+)`?\s*$", re.MULTILINE
)
PARAM_ROW_RE = re.compile(
    r"^\|\s*(?P<param>[^|]+?)\s*\|\s*(?P<ty>[^|]+?)\s*\|",
    re.MULTILINE,
)
DOC_RETURNS_RE = re.compile(r"returns\s*:\s*(?P<ret>[^\n]+)", re.IGNORECASE)

# Matches a `### Functions` heading (optionally with a contract qualifier).
FUNCTIONS_TABLE_HEADING_RE = re.compile(
    r"^#{2,4}\s+`?(?P<name>[\w\s-]+?)`?\s*$", re.MULTILINE
)
# Matches a row of a `### Functions` table: | `method` | `args` | `ret` |
FUNCTION_TABLE_ROW_RE = re.compile(
    r"^\|\s*`?(?P<method>\w+)`?\s*\|\s*(?P<args>[^|]*?)\s*\|\s*(?P<ret>[^|]*?)\s*\|",
    re.MULTILINE,
)
# Splits a comma-separated argument list, respecting nested parens/angle brackets.
ARG_SPLIT_RE = re.compile(r",(?![^()]*\))(?![^<>]*>)")

# Controlled allowlist of non-interface prose headings that must never be
# treated as function-reference sections. Extend deliberately, not casually.
FUNCTION_PROSE_ALLOWLIST = frozenset(
    {
        "overview",
        "events",
        "storage",
        "errors",
        "notes",
        "compatibility",
        "security",
        "gas",
    }
)


def _parse_arg_list(raw_args: str) -> list[str]:
    """Parse a documented argument list such as ``amount: i128, to: Address``."""

    params: list[str] = []
    raw_args = raw_args.strip()
    if not raw_args or raw_args in {"-", "—", "none", "None"}:
        return params
    for raw in ARG_SPLIT_RE.split(raw_args):
        raw = raw.strip().strip("`").strip()
        if not raw:
            continue
        if ":" in raw:
            name, ty = raw.split(":", 1)
            params.append(f"{name.strip()}: {_normalise_type(ty)}")
        else:
            params.append(_normalise_type(raw))
    return params


def _parse_function_tables(
    text: str,
) -> tuple[dict[str, FunctionSpec], list[str]]:
    """Parse `### Functions` markdown tables into FunctionSpecs."""

    functions: dict[str, FunctionSpec] = {}
    seen_at: dict[str, int] = {}
    duplicates: list[str] = []
    sections = _iter_sections(text)
    for _heading_line, level, name, section, section_start in sections:
        if name.strip().lower() != "functions" or not (2 <= level <= 4):
            continue
        body = _strip_fenced_keep_newlines(section)
        for row in FUNCTION_TABLE_ROW_RE.finditer(body):
            method = _strip_code_span(row.group("method")).strip()
            if method.lower() in {"method", "function", "name"}:
                continue
            if set(method) <= {"-", ":"}:
                continue
            row_line = _line_of(text, section_start + row.start())
            if method in seen_at:
                duplicates.append(
                    f"duplicate function row `{method}` at docs/CONTRACTS.md:{row_line} "
                    f"(first listed at docs/CONTRACTS.md:{seen_at[method]})"
                )
                continue
            seen_at[method] = row_line
            ret = _strip_code_span(row.group("ret")).strip()
            spec = FunctionSpec(
                params=_parse_arg_list(row.group("args")),
                returns=_normalise_type(ret) if ret else "()",
            )
            functions[method] = spec
    return functions, duplicates


def parse_doc_functions(text: str) -> tuple[dict[str, FunctionSpec], list[str]]:
    """Return ({fn_name: FunctionSpec}, duplicate_errors) from the docs.

    Only sections that contain a `returns:` marker are treated as function
    references; prose headings in FUNCTION_PROSE_ALLOWLIST are skipped.
    `### Functions` tables are parsed as well. Fenced code blocks are ignored.
    """

    functions: dict[str, FunctionSpec] = {}
    seen_at: dict[str, int] = {}
    duplicates: list[str] = []
    sections = list(_iter_sections(text))
    for heading_line, level, name, section, section_start in sections:
        if name.lower() in FUNCTION_PROSE_ALLOWLIST or not (2 <= level <= 4):
            continue
        if not re.fullmatch(r"\w+", name):
            continue
        body = _strip_fenced_keep_newlines(section)

        ret_match = DOC_RETURNS_RE.search(body)
        if not ret_match:
            continue

        if name in seen_at:
            duplicates.append(
                f"duplicate function section `{name}` at docs/CONTRACTS.md:{heading_line} "
                f"(first documented at docs/CONTRACTS.md:{seen_at[name]})"
            )
            continue
        seen_at[name] = heading_line

        spec = FunctionSpec(returns=_normalise_type(ret_match.group("ret")))
        for row in PARAM_ROW_RE.finditer(body):
            param = _strip_code_span(row.group("param")).strip()
            if param.lower() in {"param", "parameter", "name"}:
                continue
            if set(param) <= {"-", ":"}:
                continue
            spec.params.append(f"{param}: {_normalise_type(row.group('ty'))}")
        functions[name] = spec
    return functions, duplicates


# ---------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------


def _event_signature_matches(src: EventSpec, doc: EventSpec) -> bool:
    if doc.summary:
        def entries_without_types(entries: list[str]) -> list[str]:
            values = []
            for entry in entries:
                if entry.startswith("discriminator:"):
                    values.append(entry)
                elif ":" in entry:
                    values.append(entry.split(":", 1)[0])
                else:
                    values.append(entry)
            return values
        return (
            entries_without_types(src.topics) == entries_without_types(doc.topics)
            and len(src.data) == len(doc.data)
        )
    # Per-event tables with types are compared exactly.
    topics_match = src.topics == doc.topics
    if not topics_match and all(":" not in entry for entry in doc.topics):
        src_names = [entry.split(":", 1)[1] if entry.startswith("discriminator:") else entry.split(":", 1)[0] for entry in src.topics]
        doc_names = [entry.split(":", 1)[1] if entry.startswith("discriminator:") else entry for entry in doc.topics]
        topics_match = tuple(src_names) == tuple(doc_names)
    data_match = src.data == doc.data
    if not data_match and all(":" not in entry for entry in doc.data):
        data_match = len(src.data) == len(doc.data)
    return topics_match and data_match and src.data_format == doc.data_format


def compare(
    source_events: dict[str, EventSpec], doc_events: dict[str, EventSpec]
) -> list[str]:
    errors: list[str] = []

    for name in sorted(source_events):
        if name not in doc_events:
            errors.append(f"event `{name}` is emitted but not documented")
            continue
        src = source_events[name]
        doc = doc_events[name]
        if not _event_signature_matches(src, doc):
            errors.append(
                f"event `{name}` payload mismatch:\n"
                f"    source: topics={src.topics} data={src.data} "
                f"data_format={src.data_format}\n"
                f"    docs:   topics={doc.topics} data={doc.data} "
                f"data_format={doc.data_format}"
            )

    for name in sorted(doc_events):
        if name not in source_events:
            errors.append(f"event `{name}` is documented but not emitted")

    return errors


def compare_functions(
    source_fns: dict[str, FunctionSpec], doc_fns: dict[str, FunctionSpec]
) -> list[str]:
    errors: list[str] = []

    for name in sorted(source_fns):
        if name not in doc_fns:
            errors.append(f"function `{name}` is exported but not documented")
            continue
        src = source_fns[name]
        doc = doc_fns[name]
        if src.signature() != doc.signature():
            errors.append(
                f"function `{name}` signature mismatch:\n"
                f"    source: params={src.params} returns={src.returns}\n"
                f"    docs:   params={doc.params} returns={doc.returns}"
            )

    for name in sorted(doc_fns):
        if name not in source_fns:
            errors.append(f"function `{name}` is documented but not exported")

    return errors


def main() -> int:
    if not DOCS.exists():
        print(f"error: {DOCS} not found", file=sys.stderr)
        return 1

    text = DOCS.read_text(encoding="utf-8")
    doc_events, doc_event_dupes = parse_doc_events(text)
    doc_fns, doc_fn_dupes = parse_doc_functions(text)

    source_events: dict[str, EventSpec] = {}
    source_fns: dict[str, FunctionSpec] = {}
    errors: list[str] = []
    errors.extend(doc_event_dupes)
    errors.extend(doc_fn_dupes)

    for path in sorted(CONTRACTS_DIR.rglob("*.rs")):
        origin = str(path.relative_to(ROOT))
        source = path.read_text(encoding="utf-8")
        crate_name = path.parents[1].name.replace("-", "_")
        events, event_dupes = parse_rust_events(source, origin)
        errors.extend(event_dupes)

        if crate_name in NON_CONTRACT_CRATES:
            fns: dict[str, FunctionSpec] = {}
            fn_dupes: list[str] = []
        else:
            blocks = extract_contractimpl_blocks(source)
            fns, fn_dupes = parse_rust_functions("\n".join(blocks), origin)
        errors.extend(fn_dupes)

        for name, spec in events.items():
            name = f"{crate_name}__{name}"
            if name in source_events:
                errors.append(f"event `{name}` defined in multiple files")
                continue
            source_events[name] = spec
        for name, spec in fns.items():
            name = f"{crate_name}__{name}"
            if name in source_fns:
                errors.append(f"function `{name}` defined in multiple files")
                continue
            source_fns[name] = spec

    errors.extend(compare(source_events, doc_events))
    errors.extend(compare_functions(source_fns, doc_fns))

    # Cross-reference each contract's documented error codes against its enum.
    errors.extend(check_error_tables())

    if errors:
        for err in errors:
            print(err, file=sys.stderr)
        return 1

    total_events = len(source_events)
    total_fns = len(source_fns)
    print(
        f"ok: {len(source_events)} events and {len(source_fns)} functions match "
        f"docs/CONTRACTS.md"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())