"""Run-relative evidence for checks built outside the stage runner."""
from __future__ import annotations

from pathlib import Path

from chipflow.runner.execution import sha256_file
from chipflow.runner.results import Artifact, CheckResult, CheckStatus


class Evidence:
    """Collects run-relative artifacts with their hashes and the inputs they judged."""

    def __init__(self, run_dir: Path, inputs: dict[str, str]):
        self.run_dir = Path(run_dir)
        self.inputs = inputs

    def art(self, path: Path) -> Artifact:
        return Artifact(str(Path(path).resolve().relative_to(self.run_dir.resolve())), sha256_file(path))

    def result(self, check: str, ok: bool, message: str, files: list[Path]) -> CheckResult:
        return CheckResult(check, CheckStatus.PASS if ok else CheckStatus.FAIL, message,
                           tuple(self.art(f) for f in files), dict(self.inputs))


def not_run(check: str, message: str) -> CheckResult:
    return CheckResult(check, CheckStatus.NOT_RUN, message)
