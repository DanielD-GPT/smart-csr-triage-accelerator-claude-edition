import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    report = ROOT / "reports" / "coverage.json"
    report.parent.mkdir(exist_ok=True)
    for args in (
        ("-m", "coverage", "run", "-m", "pytest", "-q"),
        ("-m", "coverage", "json", "-o", str(report)),
        (
            str(ROOT / "scripts" / "coverage_gate.py"),
            str(report),
            "--baseline",
            str(ROOT / "config" / "coverage_baseline.json"),
        ),
    ):
        subprocess.run([sys.executable, *args], cwd=ROOT, check=True)


if __name__ == "__main__":
    main()
