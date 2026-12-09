import argparse
import json
from pathlib import Path
from typing import TypedDict


class Counts(TypedDict):
    covered_lines: int
    num_statements: int
    covered_branches: int
    num_branches: int


class FileResult(TypedDict):
    summary: Counts
    missing_lines: list[int]
    missing_branches: list[list[int]]


SCOPES = {
    "policy.py": "src/triage/policy.py",
    "triage": "src/triage/",
    "integrations": "src/integrations/",
    "reviewer_app": "src/reviewer_app/",
    "jobs": "src/jobs/",
    "repository": "",
}


def tally(files: dict[str, FileResult], prefix: str) -> tuple[int, int, int, int]:
    members = [r["summary"] for name, r in files.items() if name.startswith(prefix)]
    return (
        sum(r["covered_lines"] for r in members),
        sum(r["num_statements"] for r in members),
        sum(r["covered_branches"] for r in members),
        sum(r["num_branches"] for r in members),
    )


def percent(hit: int, total: int) -> str:
    return f"{100 * hit / total:.2f}%" if total else "n/a"


def report(path: Path, baseline: dict[str, list[int]] | None = None) -> list[str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not data["meta"]["branch_coverage"]:
        raise ValueError("Coverage report must contain branch coverage")
    files: dict[str, FileResult] = {
        name.replace("\\", "/"): value for name, value in data["files"].items()
    }
    failures: list[str] = []
    for label, prefix in SCOPES.items():
        lines, statements, covered, branches = tally(files, prefix)
        floor = {"policy.py": 100, "triage": 90, "repository": 80}.get(label, 80)
        print(
            f"{label:<14} lines {percent(lines, statements):>7} ({lines}/{statements}); "
            f"branches {percent(covered, branches):>7} ({covered}/{branches})"
        )
        if not branches or covered * 100 < floor * branches:
            failures.append(f"{label} branch coverage must be at least {floor}%")
        if label == "policy.py" and (not statements or lines != statements):
            failures.append("policy.py line coverage must be 100%")
        if baseline is not None:
            baseline_lines, baseline_statements, baseline_covered, baseline_branches = baseline[
                label
            ]
            if lines * baseline_statements < baseline_lines * statements:
                failures.append(f"{label} line coverage regressed below the committed baseline")
            if covered * baseline_branches < baseline_covered * branches:
                failures.append(f"{label} branch coverage regressed below the committed baseline")
    print("\nTen lowest-covered files (line coverage, then branch coverage):")

    def rank(entry: tuple[str, FileResult]) -> tuple[float, float, str]:
        name, result = entry
        s = result["summary"]
        return (
            s["covered_lines"] / s["num_statements"],
            s["covered_branches"] / s["num_branches"] if s["num_branches"] else 1,
            name,
        )

    nonempty = [(name, r) for name, r in files.items() if r["summary"]["num_statements"]]
    for name, r in sorted(nonempty, key=rank)[:10]:
        s = r["summary"]
        missing = ",".join(str(line) for line in r["missing_lines"]) or "none"
        print(
            f"{name}: lines {percent(s['covered_lines'], s['num_statements'])}, "
            f"branches {percent(s['covered_branches'], s['num_branches'])}; "
            f"missing lines: {missing}"
        )
    return failures


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Enforce exact line and branch coverage thresholds."
    )
    parser.add_argument("report", type=Path)
    parser.add_argument("--baseline", type=Path)
    args = parser.parse_args()
    baseline = json.loads(args.baseline.read_text(encoding="utf-8")) if args.baseline else None
    failures = report(args.report, baseline)
    if failures:
        raise SystemExit("\n".join(failures))


if __name__ == "__main__":
    main()
