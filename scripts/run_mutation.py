import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
TARGETS = ("policy", "normalize")


def mutate(target: str, report: Path) -> Counter[str]:
    exe = Path(sys.executable).parent / ("cosmic-ray.exe" if os.name == "nt" else "cosmic-ray")
    if not exe.exists():
        raise FileNotFoundError("Install requirements-mutation.lock in the project virtualenv.")
    with TemporaryDirectory(prefix=f"{target}-", dir=report) as directory:
        work = Path(directory)
        shutil.copytree(ROOT / "src", work / "src", ignore=shutil.ignore_patterns("__pycache__"))
        (work / "tests").mkdir()
        for name in ("conftest.py", f"test_{target}.py"):
            shutil.copyfile(ROOT / "tests" / name, work / "tests" / name)
        shutil.copytree(ROOT / "data" / "sample", work / "data" / "sample")
        command = (
            f"{shlex.quote(sys.executable)} -B -m pytest -o addopts= -q -x tests/test_{target}.py"
        )
        config = work / "config.toml"
        config.write_text(
            "[cosmic-ray]\n"
            f'module-path = "src/triage/{target}.py"\n'
            "timeout = 20\n"
            f"test-command = {json.dumps(command)}\n"
            '[cosmic-ray.distributor]\nname = "local"\n',
            encoding="utf-8",
        )
        database = work / "session.sqlite"
        env = os.environ | {
            "PYTHONPATH": str(work / "src"),
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "PYTEST_ADDOPTS": "",
            "PYTHONDONTWRITEBYTECODE": "1",
        }

        def run(*args: str) -> str:
            result = subprocess.run(
                [str(exe), *args],
                cwd=work,
                env=env,
                stdout=subprocess.PIPE,
                encoding="utf-8",
                timeout=2400,
            )
            if result.returncode:
                raise RuntimeError(f"{target}: Cosmic Ray {args[0]} failed:\n{result.stdout}")
            return result.stdout

        # Show pytest stderr directly: the mutation runner captures stdout only.
        subprocess.run(shlex.split(command), cwd=work, env=env, check=True, timeout=60)
        run("init", str(config), str(database))
        run("exec", str(config), str(database))
        raw = run("dump", str(database))
        (report / f"{target}.jsonl").write_text(raw, encoding="utf-8")
        counts: Counter[str] = Counter()
        for line in raw.splitlines():
            _, outcome = json.loads(line)
            if outcome is None:
                counts["pending"] += 1
            elif outcome["worker_outcome"] != "normal" or outcome["test_outcome"] not in (
                "killed",
                "survived",
            ):
                counts["invalid"] += 1
            elif outcome["test_outcome"] == "killed" and outcome.get("output") == "timeout":
                counts["timeout"] += 1
            else:
                counts[outcome["test_outcome"]] += 1
        return counts


def main() -> None:
    parser = argparse.ArgumentParser(description="Run isolated Cosmic Ray mutation sessions.")
    parser.add_argument("--out", type=Path, default=ROOT / "reports" / "mutation")
    parser.add_argument("--minimum", type=float, default=85)
    args = parser.parse_args()
    report = args.out.resolve()
    report.mkdir(parents=True, exist_ok=True)
    total: Counter[str] = Counter()
    with ThreadPoolExecutor(max_workers=2) as pool:
        runs = {target: pool.submit(mutate, target, report) for target in TARGETS}
        for target, result in runs.items():
            counts = result.result()
            print(f"{target}: {dict(counts)}")
            total.update(counts)
    tested = total["killed"] + total["survived"] + total["timeout"]
    score = 100 * total["killed"] / tested if tested else 0
    print(f"Mutation score: {score:.2f}% without credit for timeouts")
    if total["pending"] or total["invalid"] or not tested or score < args.minimum:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
