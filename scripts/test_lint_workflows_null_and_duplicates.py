"""Null runner/uses values and duplicate YAML keys must be rejected."""
import importlib.util
import textwrap
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "lint_workflows.py"
spec = importlib.util.spec_from_file_location("lint_workflows_nd", SCRIPT)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def _lint(tmp_path, text):
    f = tmp_path / "wf.yml"
    f.write_text(textwrap.dedent(text), encoding="utf-8")
    return mod._lint_file(f)


def test_null_runs_on_rejected(tmp_path):
    errs = _lint(tmp_path, """\
        jobs:
          a:
            runs-on:
            steps:
              - run: echo hi
        """)
    assert any("`runs-on`" in e and "wf.yml" in e for e in errs)


def test_null_uses_rejected(tmp_path):
    errs = _lint(tmp_path, """\
        jobs:
          a:
            uses:
        """)
    assert any("`uses`" in e for e in errs)


def test_expression_runner_and_reusable_ref_accepted(tmp_path):
    assert not _lint(tmp_path, """\
        jobs:
          a:
            runs-on: ${{ matrix.os }}
            steps:
              - run: echo hi
          b:
            uses: org/repo/.github/workflows/w.yml@main
        """)


def test_duplicate_job_ids_rejected(tmp_path):
    errs = _lint(tmp_path, """\
        jobs:
          a:
            runs-on: ubuntu-latest
            steps:
              - run: echo 1
          a:
            runs-on: ubuntu-latest
            steps:
              - run: echo 2
        """)
    assert errs and "wf.yml" in errs[0] and "duplicate key `a`" in errs[0]


def test_missing_jobs_rejected(tmp_path):
    errs = _lint(tmp_path, """\
        name: Missing jobs
        """)
    assert any("`jobs`" in e and "wf.yml" in e for e in errs)


def test_null_jobs_rejected(tmp_path):
    errs = _lint(tmp_path, """\
        name: Null jobs
        jobs:
        """)
    assert any("`jobs`" in e and "wf.yml" in e for e in errs)


def test_empty_jobs_rejected(tmp_path):
    errs = _lint(tmp_path, """\
        name: Empty jobs
        jobs: {}
        """)
    assert any("`jobs`" in e and "wf.yml" in e for e in errs)


def test_valid_workflow_with_jobs_accepted(tmp_path):
    assert not _lint(tmp_path, """\
        name: Valid
        jobs:
          a:
            runs-on: ubuntu-latest
            steps:
              - run: echo hi
        """)
