#!/usr/bin/env python3
"""Lint every GitHub Actions workflow file in .github/workflows/.

Checks:
  - Valid YAML.
  - Every job has either (runs-on + steps) or a reusable-workflow reference
    (jobs.<id>.uses).  Jobs that have a name but no runner, no steps, and no
    reusable reference are incomplete stubs and are rejected.

Usage:
    python3 scripts/lint_workflows.py

Exit code 0 when all workflow files pass, 1 otherwise.
"""

from __future__ import annotations

import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS_DIR = ROOT / ".github" / "workflows"


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate mapping keys instead of overwriting."""

    def construct_mapping(self, node, deep=False):
        seen = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=True)
            if isinstance(key, (str, int, float, bool)) or key is None:
                if key in seen:
                    raise yaml.YAMLError(
                        f"duplicate key `{key}` at line {key_node.start_mark.line + 1}"
                    )
                seen.add(key)
        return super().construct_mapping(node, deep)


def _lint_file(path: Path) -> list[str]:
    """Return a list of error strings for a single workflow file."""
    errors: list[str] = []

    try:
        doc = yaml.load(path.read_text(encoding="utf-8"), Loader=_UniqueKeyLoader)
    except yaml.YAMLError as exc:
        return [f"{path.name}: YAML parse error: {exc}"]

    if not isinstance(doc, dict):
        return [f"{path.name}: top-level value is not a mapping"]

    if "jobs" not in doc:
        errors.append(f"{path.name}: missing `jobs` mapping")
        return errors

    jobs = doc.get("jobs")
    if not isinstance(jobs, dict):
        errors.append(f"{path.name}: `jobs` is not a mapping")
        return errors

    if not jobs:
        errors.append(f"{path.name}: `jobs` mapping is empty")
        return errors

    for job_id, job in jobs.items():
        if not isinstance(job, dict):
            errors.append(f"{path.name}: job `{job_id}` is not a mapping")
            continue

        has_steps = isinstance(job.get("steps"), list) and len(job["steps"]) > 0
        has_steps_key = "steps" in job
        has_runner = job.get("runs-on") not in (None, "", [], {})
        has_uses = job.get("uses") not in (None, "")  # reusable workflow reference
        for field in ("runs-on", "uses"):
            if field in job and not (has_runner if field == "runs-on" else has_uses):
                errors.append(
                    f"{path.name}: job `{job_id}` has a null or empty `{field}` value"
                )

        if has_uses:
            # A reusable-workflow job needs only `uses`; runner and steps are
            # not permitted alongside it.
            if has_runner or has_steps_key:
                errors.append(
                    f"{path.name}: job `{job_id}` mixes `uses` with "
                    f"`runs-on`/`steps` (not allowed for reusable workflows)"
                )
        elif has_runner and has_steps:
            for i, step in enumerate(job["steps"]):
                if not isinstance(step, dict):
                    errors.append(
                        f"{path.name}: job `{job_id}` step {i} is not a mapping"
                    )
                    continue
                has_run = step.get("run") not in (None, "")
                has_step_uses = step.get("uses") not in (None, "")
                if not (has_run or has_step_uses):
                    errors.append(
                        f"{path.name}: job `{job_id}` step {i} must define "
                        f"`run` or `uses`"
                    )
        elif has_runner and not has_steps:
            errors.append(
                f"{path.name}: job `{job_id}` has `runs-on` but no `steps`"
            )
        elif has_steps and not has_runner:
            errors.append(
                f"{path.name}: job `{job_id}` has `steps` but no `runs-on`"
            )
        else:
            # Neither a reusable reference nor a runner+steps definition.
            errors.append(
                f"{path.name}: job `{job_id}` is incomplete "
                f"(missing `runs-on` and `steps`, or a reusable `uses` reference)"
            )

    return errors


def lint(workflows_dir: Path = WORKFLOWS_DIR) -> list[str]:
    """Lint all workflow files under *workflows_dir* and return all errors."""
    errors: list[str] = []
    yml_files = sorted(workflows_dir.glob("*.yml")) + sorted(
        workflows_dir.glob("*.yaml")
    )
    if not yml_files:
        errors.append(f"no workflow files found in {workflows_dir}")
        return errors
    for path in yml_files:
        errors.extend(_lint_file(path))
    return errors


def main() -> int:
    errors = lint()
    if errors:
        for err in errors:
            print(err, file=sys.stderr)
        return 1
    workflow_count = len(
        list(WORKFLOWS_DIR.glob("*.yml")) + list(WORKFLOWS_DIR.glob("*.yaml"))
    )
    print(f"ok: {workflow_count} workflow file(s) passed lint")
    return 0


if __name__ == "__main__":
    sys.exit(main())
