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


def test_explicit_topics_and_fields_are_parsed():
    events, duplicates = check_events.parse_rust_events(
        """
        #[contractevent(topics = ["plan"], data_format = "single-value")]
        pub struct PlanCreatedEvent {
            #[topic]
            pub publisher: Address,
            pub price_per_cycle: i128,
        }
        """
    )
    assert duplicates == []
    assert set(events) == {"PlanCreatedEvent"}
    spec = events["PlanCreatedEvent"]
    assert spec.data_format == "single-value"
    assert "discriminator: plan" in spec.topics
    assert "publisher: Address" in spec.topics
    assert spec.data == ["price_per_cycle: i128"]


def test_generic_and_tuple_parameter_types_are_preserved():
    rust = """
    #[contractimpl]
    impl Contract {
        pub fn check_leases(
            env: Env,
            leases: soroban_sdk::Vec<(String, Address)>,
            limit: u32,
        ) -> bool {
            true
        }
    }
    """
    blocks = check_events.extract_contractimpl_blocks(rust)
    functions, duplicates = check_events.parse_rust_functions("\n".join(blocks))
    assert duplicates == []
    assert set(functions) == {"check_leases"}
    assert functions["check_leases"].params == [
        "env: Env",
        "leases: soroban_sdk::Vec<(String, Address)>",
        "limit: u32",
    ]
    assert functions["check_leases"].returns == "bool"


def test_non_contract_public_helpers_are_excluded():
    rust = """
    #[contractimpl]
    impl Contract {
        pub fn real_entrypoint(env: Env) {}
    }

    impl Contract {
        pub fn helper_not_exported(env: Env) {}
    }

    pub fn free_helper() {}
    """
    blocks = check_events.extract_contractimpl_blocks(rust)
    functions, _ = check_events.parse_rust_functions("\n".join(blocks))
    assert set(functions) == {"real_entrypoint"}


def test_commented_out_rust_declarations_are_ignored():
    """Issue #313: line-commented functions and block-commented events are excluded."""
    rust = """
    #[contractevent]
    pub struct RealEvent {
        #[topic]
        pub id: u64,
        pub amount: i128,
    }

    /*
    #[contractevent(topics = ["ghost"], data_format = "single-value")]
    pub struct CommentedEvent {
        #[topic]
        pub id: u64,
    }
    */

    #[contractimpl]
    impl Contract {
        // pub fn commented_out(env: Env, amount: i128) {}
        pub fn real_entrypoint(env: Env, amount: i128) {}

        /*
        pub fn block_commented_out(env: Env) {}
        */
    }
    """
    events, event_dupes = check_events.parse_rust_events(rust)
    assert event_dupes == []
    assert set(events) == {"RealEvent"}
    assert "CommentedEvent" not in events
    assert "ghost" not in events

    blocks = check_events.extract_contractimpl_blocks(rust)
    functions, fn_dupes = check_events.parse_rust_functions("\n".join(blocks))
    assert fn_dupes == []
    assert set(functions) == {"real_entrypoint"}
    assert "commented_out" not in functions
    assert "block_commented_out" not in functions


def test_comment_markers_inside_strings_do_not_hide_real_declarations():
    rust = """
    #[contractevent]
    pub struct RealEvent {
        #[topic]
        pub note: String,
    }

    #[contractimpl]
    impl Contract {
        pub fn real_entrypoint(env: Env) {
            let url = "https://example.com/*not a comment*/";
            let _ = url;
        }
    }
    """
    events, _ = check_events.parse_rust_events(rust)
    assert set(events) == {"RealEvent"}

    blocks = check_events.extract_contractimpl_blocks(rust)
    functions, _ = check_events.parse_rust_functions("\n".join(blocks))
    assert set(functions) == {"real_entrypoint"}
