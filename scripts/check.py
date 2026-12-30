"""Run the shared local/CI quality gate with Fake models and isolated outputs."""

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]


def run(command: list[str], directory: Path = ROOT) -> None:
    """Stop on the first failed check instead of hiding a partial failure."""
    subprocess.run(command, cwd=directory, check=True, timeout=600)


def check_backend() -> None:
    python = sys.executable
    # Nested worktrees plus pytest case names and episode UUIDs can exceed MAX_PATH.
    if sys.platform == "win32":
        output = Path(tempfile.mkdtemp(prefix="al-quality-"))
    else:
        output = ROOT / "artifacts" / "quality" / str(uuid4())
        output.mkdir(parents=True)
    print(f"Python/regression evidence: {output}", flush=True)
    paths = ["packages", "tests", "scripts", "apps/api"]
    run([python, "-m", "ruff", "format", "--check", *paths])
    run([python, "-m", "ruff", "check", *paths])
    run([python, "-m", "mypy"])
    run([python, "-m", "pytest", "-q", "--basetemp", str(output / "pytest")])
    for name in ("course-smoke", "course-four-categories", "course-runtime", "course-timeout"):
        run(
            [
                python,
                "-m",
                "scripts.run_regression",
                f"benchmarks/regression/{name}.json",
                "--artifacts-dir",
                str(output / "regression"),
            ]
        )
    run([python, "-m", "scripts.context_ablation", "--artifacts-dir", str(output / "context")])


def main() -> int:
    """Run the complete local gate or a single independent CI job."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", choices=("backend", "frontend", "audit", "browser"))
    only = parser.parse_args().only
    if only in (None, "backend", "browser"):
        for suite in ("python", "java"):
            run([sys.executable, "-m", "scripts.import_bfcl_subset", "--suite", suite])
    if only in (None, "backend"):
        check_backend()
    if only != "backend":
        npm = shutil.which("npm.cmd") or shutil.which("npm")
        if npm is None:
            raise RuntimeError("Install Node.js 22.21+ and run npm ci in apps/web first")
        web = ROOT / "apps/web"
        if only in (None, "frontend"):
            run([npm, "run", "typecheck"], web)
            run([npm, "run", "build"], web)
            run([npm, "test"], web)
        if only in (None, "audit"):
            run(
                [
                    npm,
                    "audit",
                    "--audit-level=high",
                    "--registry=https://registry.npmjs.org",
                    "--offline=false",
                    "--cache",
                    str(ROOT / "artifacts/npm-cache"),
                ],
                web,
            )
        if only in (None, "browser"):
            run([npm, "run", "test:e2e"], web)
            print("Browser evidence: artifacts/playwright-report")
    run(["git", "diff", "--check"])
    print(f"Passed: {only or 'full quality gate'} (Fake only)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
