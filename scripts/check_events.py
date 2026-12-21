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


def _normalise_type(ty: str) -> str:
    return re.sub(r"\s+", " ", ty.strip())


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

        spec = EventSpec(data_format=data_format)
        discriminator = re.search(r'topics\s*=\s*\[\s*"([^"]+)"', header)
        if discriminator:
            spec.topics.append(f"discriminator: {discriminator.group(1)}")

        previous = 0
        for field_name, field_type, offset in _parse_struct_fields(body):
            prefix = body[previous:offset]
            target = spec.topics if TOPIC_ATTR_RE.search(prefix) else spec.data
            target.append(f"{field_name}: {_normalise_type(field_type)}")
            previous = offset + 1
        events[name] = spec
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


def parse_doc_events(text: str) -> tuple[dict[str, EventSpec], list[str]]:
    """Return ({event_name: EventSpec}, duplicate_errors) from the docs.

    Duplicate event sections and duplicate rows within a section are reported
    with their line numbers before any set comparison.
    """

    events: dict[str, EventSpec] = {}
    seen_at: dict[str, int] = {}
    duplicates: list[str] = []
    headings = list(EVENT_HEADING_RE.finditer(text))
    for idx, heading in enumerate(headings):
        name = heading.group("name")
        start = heading.end()
        end = headings[idx + 1].start() if idx + 1 < len(headings) else len(text)
        section = text[start:end]

        rows = list(TABLE_ROW_RE.finditer(section))
        if not rows:
            continue

        heading_line = _line_of(text, heading.start())
        if name in seen_at:
            duplicates.append(
                f"duplicate event section `{name}` at docs/CONTRACTS.md:{heading_line} "
                f"(first documented at docs/CONTRACTS.md:{seen_at[name]})"
            )
            continue
        seen_at[name] = heading_line

        fmt_match = DOC_DATA_FORMAT_RE.search(section)
        spec = EventSpec(
            data_format=fmt_match.group("fmt") if fmt_match else "single-value"
        )
        row_seen: dict[tuple[str, str], int] = {}
        for row in rows:
            kind = row.group("kind").lower()
            field_name = row.group("field").strip()
            row_line = _line_of(text, start + row.start())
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
        events[name] = spec
    return events, duplicates


def parse_doc_functions(text: str) -> tuple[dict[str, FunctionSpec], list[str]]:
    """Return ({fn_name: FunctionSpec}, duplicate_errors) from the docs.

    Only sections that contain a `returns:` marker are treated as function
    references; prose headings in FUNCTION_PROSE_ALLOWLIST are skipped.
    """

    functions: dict[str, FunctionSpec] = {}
    seen_at: dict[str, int] = {}
    duplicates: list[str] = []
    headings = list(FUNCTION_HEADING_RE.finditer(text))
    for idx, heading in enumerate(headings):
        name = heading.group("name")
        if name.lower() in FUNCTION_PROSE_ALLOWLIST:
            continue
        start = heading.end()
        end = headings[idx + 1].start() if idx + 1 < len(headings) else len(text)
        section = text[start:end]

        ret_match = DOC_RETURNS_RE.search(section)
        if not ret_match:
            continue

        heading_line = _line_of(text, heading.start())
        if name in seen_at:
            duplicates.append(
                f"duplicate function section `{name}` at docs/CONTRACTS.md:{heading_line} "
                f"(first documented at docs/CONTRACTS.md:{seen_at[name]})"
            )
            continue
        seen_at[name] = heading_line

        spec = FunctionSpec(returns=_normalise_type(ret_match.group("ret")))
        for row in PARAM_ROW_RE.finditer(section):
            param = row.group("param").strip()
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
        if src.signature() != doc.signature():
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
        events, event_dupes = parse_rust_events(source, origin)
        errors.extend(event_dupes)

        crate_name = path.parents[1].name.replace("-", "_")
        if crate_name in NON_CONTRACT_CRATES:
            # Shared helper crate: no deployed endpoints to compare.
            fns: dict[str, FunctionSpec] = {}
            fn_dupes: list[str] = []
        else:
            # Only contractimpl blocks expose callable entrypoints. Different
            # contracts can export the same name with different arguments.
            blocks = extract_contractimpl_blocks(source)
            fns, fn_dupes = parse_rust_functions("\n".join(blocks), origin)
        errors.extend(fn_dupes)

        for name, spec in events.items():
            name = crate_name + "__" + name
            if name in source_events:
                errors.append(f"event `{name}` defined in multiple files")
                continue
            source_events[name] = spec
        for name, spec in fns.items():
            name = crate_name + "__" + name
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

    print(
        f"ok: {len(source_events)} events and {len(source_fns)} functions match "
        f"docs/CONTRACTS.md"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())