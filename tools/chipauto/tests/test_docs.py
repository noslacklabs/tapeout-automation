"""Keep the documentation true to the tool: links resolve, repository paths exist and every command shown runs."""
from __future__ import annotations

import scl_standin  # noqa: F401  (sets the stand-in SCL profile)
import contextlib
import importlib.util
import io
from pathlib import Path
import re
import shlex
import unittest

from chipauto.cli import main

REPO = Path(__file__).resolve().parents[3]
CURRENT = ["README.md", "docs/README.md", "docs/quickstart.md", "docs/install.md", "docs/new-project.md",
           "docs/adding-a-target.md", "docs/ci.md", "docs/librelane-target.md", "docs/signoff-checks.md",
           "docs/scl-target.md", "docs/acceptance.md", "docs/agent.md",
           "docs/dataset.md", "docs/ai-agents.md", "AGENTS.md"]
LINK = re.compile(r"(?<!\!)\[[^\]]*\]\(([^)\s]+)\)")
IMAGE = re.compile(r"\!\[[^\]]*\]\(([^)\s]+)\)")
REPO_PATH = re.compile(r"`((?:tools|projects|nix|scripts|docker|toolchains|docs|\.github)/[^`\s<>*]+)`")
FENCE = re.compile(r"```(?:bash|sh)?\n(.*?)```", re.S)


def _slug(heading: str) -> str:
    text = re.sub(r"[`*_\[\]()]", "", heading.strip().lower())
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def _anchors(path: Path) -> set[str]:
    return {_slug(m.group(1)) for m in re.finditer(r"^#+ (.+)$", path.read_text(encoding="utf-8"), re.M)}


@unittest.skipUnless((REPO / "docs").is_dir() and (REPO / "README.md").is_file(), "repository docs not present")
class DocsTests(unittest.TestCase):
    def pages(self, names=None):
        if names is None:
            return [REPO / "README.md", REPO / "CHANGELOG.md", *sorted((REPO / "docs").glob("*.md"))]
        return [REPO / n for n in names]

    def test_current_pages_exist(self):
        for page in self.pages(CURRENT):
            self.assertTrue(page.is_file(), page)

    def test_every_relative_link_resolves(self):
        broken = []
        for page in self.pages():
            text = page.read_text(encoding="utf-8")
            for target in [*LINK.findall(text), *IMAGE.findall(text)]:
                if re.match(r"[a-z]+:", target):
                    continue
                if target.startswith("#"):
                    if target[1:] not in _anchors(page):
                        broken.append(f"{page.relative_to(REPO)}: {target} (no such heading)")
                    continue
                if target.startswith("../work/"):  # local evidence runs, kept out of git by design
                    continue
                file, _, anchor = target.partition("#")
                resolved = (page.parent / file).resolve()
                if not resolved.exists():
                    broken.append(f"{page.relative_to(REPO)}: {target}")
                elif anchor and page.relative_to(REPO).as_posix() in CURRENT and resolved.suffix == ".md" \
                        and anchor not in _anchors(resolved):
                    broken.append(f"{page.relative_to(REPO)}: {target} (no such heading)")
        self.assertEqual(broken, [])

    def test_repository_paths_named_in_current_pages_exist(self):
        missing = []
        for page in self.pages(CURRENT):
            for rel in REPO_PATH.findall(page.read_text(encoding="utf-8")):
                rel = rel.rstrip(".,:;")
                if "<" in rel or "local" in rel or "/builds/" in rel or "run-" in rel or "my-chip" in rel:
                    continue
                if not (REPO / rel).exists():
                    missing.append(f"{page.relative_to(REPO)}: {rel}")
        self.assertEqual(missing, [])

    def test_every_chipauto_command_shown_is_real(self):
        problems = []
        for page in self.pages(CURRENT):
            for block in FENCE.findall(page.read_text(encoding="utf-8")):
                for line in block.splitlines():
                    line = line.split(" #")[0].strip()
                    if not line.startswith("chipauto "):
                        continue
                    words = shlex.split(line)[1:]
                    command = [w for w in words if not w.startswith("-")][:2]
                    if command and command[0] not in ("pdk", "toolchain", "dataset", "spec"):
                        command = command[:1]
                    if words and words[0] == "--version":
                        continue
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                        try:
                            main([*command, "--help"])
                        except SystemExit as stop:
                            if stop.code != 0:
                                problems.append(f"{page.name}: unknown command in {line!r}")
                                continue
                    flags = {w.split("=")[0] for w in words if w.startswith("--")}
                    unknown = sorted(f for f in flags if f not in out.getvalue())
                    if unknown:
                        problems.append(f"{page.name}: {line!r} uses unknown options {unknown}")
        self.assertEqual(problems, [])

    def test_quickstart_commands_can_be_followed_by_the_image_test(self):
        spec = importlib.util.spec_from_file_location("quickstart_test", REPO / "scripts/quickstart_test.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        run, script = module.commands((REPO / "docs/quickstart.md").read_text(encoding="utf-8"))
        self.assertEqual(run[:2], ["docker", "run"])
        self.assertIn(f"{module.IMAGE}:ihp-sg13g2", run)
        for line in ("chipauto init first-chip", "chipauto build first-chip/chip.toml", "chipauto build my-chip/chip.toml"):
            self.assertIn(line, script)

    def test_open_process_pages_leave_the_confidential_target_to_its_own_page(self):
        for name in ("docs/quickstart.md", "docs/install.md", "docs/new-project.md", "docs/acceptance.md",
                     "docs/librelane-target.md", "docs/signoff-checks.md"):
            self.assertNotRegex((REPO / name).read_text(encoding="utf-8"), r"(?i)\bscl\b|\bs8\b", name)


if __name__ == "__main__":
    unittest.main()
