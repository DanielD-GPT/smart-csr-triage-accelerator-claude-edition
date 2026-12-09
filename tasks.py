import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
_PYTHON = Path(sys.executable)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run local development tasks")
    parser.add_argument(
        "task", choices=("setup", "lint", "test", "run-local", "replay", "seed-sample-data")
    )
    task = parser.parse_args().task
    expected = (ROOT / ".venv").resolve()
    if sys.version_info[:2] != (3, 12) or Path(sys.prefix).resolve() != expected:
        parser.error("Use this project's .venv Python 3.12 interpreter.")
    commands: dict[str, list[list[str]]] = {
        "setup": [
            [
                str(_PYTHON),
                "-m",
                "pip",
                "--require-virtualenv",
                "install",
                "--require-hashes",
                "-r",
                "requirements-dev.lock",
            ],
            [
                str(_PYTHON),
                "-m",
                "pip",
                "--require-virtualenv",
                "install",
                "--no-deps",
                "--no-build-isolation",
                "-e",
                ".",
            ],
        ],
        "lint": [
            [str(_PYTHON), "-m", "ruff", "check"],
            [str(_PYTHON), "-m", "ruff", "format", "--check"],
            [str(_PYTHON), "-m", "mypy"],
            [str(_PYTHON), "scripts/export_schemas.py", "--check"],
        ],
        "test": [[str(_PYTHON), "scripts/verify_coverage.py"]],
        "run-local": [["docker", "compose", "up", "--wait", "--build"]],
        "replay": [[str(_PYTHON), "eval/replay.py"]],
        "seed-sample-data": [
            ["docker", "compose", "exec", "-T", "worker", "python", "scripts/seed_sample.py"]
        ],
    }
    for command in commands[task]:
        subprocess.run(command, cwd=ROOT, check=True)


if __name__ == "__main__":
    main()
