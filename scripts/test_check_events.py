"""Tests for scripts/check_events.py."""

import importlib.util
import sys
import textwrap
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve().parent / "check_events.py"


def _load_check_events():
    spec = importlib.util.spec_from_file_location("check_events", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_events"] = module
    spec.loader.exec_module(module)
    return module


check_events = _load_check_events()


def _write(path: Path, text: str) -> Path:
    path.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")
    return path


def test_distinct_topics_with_valid_payloads_pass(tmp_path):
    rust = _write(
        tmp_path / "events.rs",
        """
        #[contractevent]
        pub struct Transfer {
            #[topic]
            pub from: Address,
            pub amount: i128,
        }

        #[contractevent]
        pub struct Mint {
            #[topic]
            pub to: Address,
            pub amount: i128,
        }
        """,
    )
    docs = _write(
        tmp_path / "EVENTS.md",
        """
        ### Transfer

        | Kind | Field | Type |
        | --- | --- | --- |
        | topic | from | Address |
        | data | amount | i128 |

        ### Mint

        | Kind | Field | Type |
        | --- | --- | --- |
        | topic | to | Address |
        | data | amount | i128 |
        """,
    )

    source_events, source_duplicates = check_events.parse_rust_events(
        rust.read_text(encoding="utf-8")
    )
    doc_events, doc_duplicates = check_events.parse_doc_events(
        docs.read_text(encoding="utf-8")
    )
    assert source_duplicates == []
    assert doc_duplicates == []
    assert check_events.compare(source_events, doc_events) == []


def test_duplicate_documentation_rows_are_reported(tmp_path):
    docs = _write(
        tmp_path / "EVENTS.md",
        """
        ### Transfer

        | Kind | Field | Type |
        | --- | --- | --- |
        | topic | from | Address |
        | data | amount | i128 |
        | data | amount | i128 |
        """,
    )

    _, duplicates = check_events.parse_doc_events(
        docs.read_text(encoding="utf-8")
    )
    assert len(duplicates) == 1
    assert "amount" in duplicates[0]


def test_duplicate_event_definitions_are_reported(tmp_path):
    rust = _write(
        tmp_path / "events.rs",
        """
        #[contractevent]
        pub struct Transfer {
            #[topic]
            pub from: Address,
            pub amount: i128,
        }

        #[contractevent]
        pub struct Transfer {
            #[topic]
            pub from: Address,
            pub amount: i128,
        }
        """,
    )

    _, duplicates = check_events.parse_rust_events(
        rust.read_text(encoding="utf-8"), "events.rs"
    )
    assert len(duplicates) == 1
    assert "`Transfer`" in duplicates[0]
    assert "events.rs:" in duplicates[0]


def test_generic_punctuation_spacing_is_normalized(tmp_path):
    source, _ = check_events.parse_rust_functions(
        "pub fn create(env: Env, plan: Plan) -> Result<Plan, Error> {}"
    )
    docs, _ = check_events.parse_doc_functions(
        textwrap.dedent(
            """
            ### Functions

            | Method | Arguments | Returns |
            | --- | --- | --- |
            | create | env: Env, plan: Plan | Result<Plan,Error> |
            """
        )
    )

    assert check_events.compare_functions(source, docs) == []


def test_different_generic_type_argument_is_detected(tmp_path):
    source, _ = check_events.parse_rust_functions(
        "pub fn create(env: Env, plan: Plan) -> Result<Plan, Error> {}"
    )
    docs, _ = check_events.parse_doc_functions(
        textwrap.dedent(
            """
            ### Functions

            | Method | Arguments | Returns |
            | --- | --- | --- |
            | create | env: Env, plan: Plan | Result<Other,Error> |
            """
        )
    )

    errors = check_events.compare_functions(source, docs)
    assert errors
    assert "signature mismatch" in errors[0]


def test_documented_code_span_type_is_normalized(tmp_path):
    rust = _write(
        tmp_path / "events.rs",
        """
        #[contractevent]
        pub struct Transfer {
            #[topic]
            pub from: Address,
            pub amount: i128,
        }
        """,
    )
    docs = _write(
        tmp_path / "EVENTS.md",
        """
        ### Transfer

        | Kind | Field | Type |
        | --- | --- | --- |
        | topic | from | `Address` |
        | data | amount | `i128` |
        """,
    )

    source, _ = check_events.parse_rust_events(rust.read_text())
    documented, _ = check_events.parse_doc_events(docs.read_text())
    assert check_events.compare(source, documented) == []

    wrong, _ = check_events.parse_doc_events(
        docs.read_text().replace("`Address`", "`String`")
    )
    assert check_events.compare(source, wrong)


def test_fenced_example_headings_are_ignored(tmp_path):
    docs = _write(
        tmp_path / "CONTRACTS.md",
        """
        # Example

        ```markdown
        ### fake

        returns: u32

        | Parameter | Type |
        | --- | --- |
        | env | Env |
        ```

        ### real

        returns: u32

        | Parameter | Type |
        | --- | --- |
        | env | Env |
        """,
    )

    functions, duplicates = check_events.parse_doc_functions(docs.read_text())
    assert duplicates == []
    assert list(functions) == ["real"]

    duplicated = docs.read_text() + textwrap.dedent(
        """
        ### real

        returns: u32

        | Parameter | Type |
        | --- | --- |
        | env | Env |
        """
    )
    _, duplicates = check_events.parse_doc_functions(duplicated)
    assert len(duplicates) == 1
    assert "docs/CONTRACTS.md:21" in duplicates[0]


def test_section_respects_heading_levels(tmp_path):
    docs = _write(
        tmp_path / "EVENTS.md",
        """
        ### Transfer

        | Kind | Field | Type |
        | --- | --- | --- |
        | topic | from | Address |

        #### Nested notes

        | data | amount | i128 |

        ### Storage notes

        | data | ignored | i128 |
        """,
    )

    events, duplicates = check_events.parse_doc_events(docs.read_text())
    assert duplicates == []
    assert list(events) == ["Transfer"]
    assert events["Transfer"].data == ["amount: i128"]


def test_grouped_event_table_is_parsed(tmp_path):
    docs = _write(
        tmp_path / "EVENTS.md",
        """
        ### Events

        | Event | Topics | Data |
        | --- | --- | --- |
        | `register` | `(symbol_short!("register"), creator)` | `vault: Address` |
        """,
    )

    events, duplicates = check_events.parse_doc_events(docs.read_text())
    assert duplicates == []
    assert events["register"].topics == ["discriminator: register", "creator"]
    assert events["register"].data == ["vault: Address"]
