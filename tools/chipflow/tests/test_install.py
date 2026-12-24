"""PDK installer and toolchain init, with a local git repository standing in for the PDK remote."""
from __future__ import annotations

import scl_standin  # noqa: F401  (sets the stand-in SCL profile)
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import tomllib
import unittest
from unittest import mock

from chipflow import install
from chipflow.cli import main
from chipflow.install import InstallError, PdkSource, check_pdk, init_toolchain, install_pdk, remove_tree
from chipflow.targets.librelane.toolchain import FLOW_TOOLS, load_toolchain

GIT = shutil.which("git")


POSIX_ONLY = unittest.skipIf(os.name == "nt", "uses POSIX shell stand-ins for EDA tools; the open toolchain is Linux-only")


def _git(*args: str, cwd: Path) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env=env).stdout.strip()


def _executable(path: Path, text: str = "#!/bin/sh\necho ok\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@unittest.skipUnless(GIT, "git not installed")
class InstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(remove_tree, self.tmp)
        remote = self.tmp / "remote"
        (remote / "ihp-sg13g2/libs.tech/librelane").mkdir(parents=True)
        (remote / "ihp-sg13g2/libs.tech/librelane/config.tcl").write_text("set ::env(X) 1\n")
        _git("init", "-q", cwd=remote)
        _git("add", ".", cwd=remote)
        _git("commit", "-q", "-m", "pdk", cwd=remote)
        # A later commit, so the installer has to fetch the pinned one rather than the tip.
        self.commit = _git("rev-parse", "HEAD", cwd=remote)
        (remote / "later.txt").write_text("later\n")
        _git("add", ".", cwd=remote)
        _git("commit", "-q", "-m", "later", cwd=remote)
        _git("config", "uploadpack.allowReachableSHA1InWant", "true", cwd=remote)
        self.source = PdkSource("ihp-sg13g2", remote.as_uri(), self.commit, "test")
        patcher = mock.patch.dict(install.PDKS, {"ihp-sg13g2": self.source})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_installs_the_pinned_commit_and_is_idempotent(self):
        logs = []
        root = install_pdk("ihp-sg13g2", self.tmp / "pdks", log=logs.append)
        self.assertEqual(root.name, f"ihp-sg13g2-{self.commit[:12]}")
        self.assertEqual(_git("rev-parse", "HEAD", cwd=root), self.commit)
        self.assertFalse((root / "later.txt").exists())
        self.assertEqual(check_pdk(root, self.source), [])
        self.assertEqual(install_pdk("ihp-sg13g2", self.tmp / "pdks", log=logs.append), root)
        self.assertIn("already installed", logs[-1])

    def test_refuses_a_modified_installation_and_cleans_a_partial_one(self):
        partial = self.tmp / "pdks" / f".ihp-sg13g2-{self.commit[:12]}.partial"
        partial.mkdir(parents=True)
        (partial / "junk").write_text("x")
        root = install_pdk("ihp-sg13g2", self.tmp / "pdks", log=lambda _: None)
        self.assertFalse(partial.exists())
        (root / "ihp-sg13g2/libs.tech/librelane/config.tcl").write_text("changed\n")
        with self.assertRaisesRegex(InstallError, "local modifications"):
            install_pdk("ihp-sg13g2", self.tmp / "pdks", log=lambda _: None)

    def test_unknown_pdk(self):
        with self.assertRaisesRegex(InstallError, "unknown open PDK"):
            install_pdk("sky999", self.tmp / "pdks")

    def _tools(self, skip: tuple[str, ...] = ()) -> Path:
        bin_dir = self.tmp / "tools/bin"
        for tool in (*FLOW_TOOLS, "iverilog", "vvp"):
            if tool not in skip:
                _executable(bin_dir / tool)
        return bin_dir

    @POSIX_ONLY
    def test_toolchain_init_writes_a_loadable_file_without_guessing_paths(self):
        root = install_pdk("ihp-sg13g2", self.tmp / "pdks", log=lambda _: None)
        librelane = _executable(self.tmp / "venv/bin/librelane")
        out = self.tmp / "tc.toml"
        init_toolchain(out, librelane, root, [str(self._tools())], [str(self.tmp / "libs")], [str(self.tmp / "site")])
        toolchain = load_toolchain(out)
        self.assertEqual(toolchain.pdk_commit, self.commit)
        self.assertEqual(toolchain.search_path, (str(self.tmp / "venv/bin"), str(self.tmp / "tools/bin"), "/usr/bin", "/bin"))
        self.assertEqual(toolchain.library_path, (str(self.tmp / "libs"),))
        self.assertEqual(toolchain.simulators["vvp"], self.tmp / "tools/bin/vvp")
        with self.assertRaisesRegex(InstallError, "exists"):
            init_toolchain(out, librelane, root, [str(self.tmp / "tools/bin")])

    @POSIX_ONLY
    def test_toolchain_init_names_missing_tools_and_omits_an_incomplete_simulator(self):
        root = install_pdk("ihp-sg13g2", self.tmp / "pdks", log=lambda _: None)
        librelane = _executable(self.tmp / "venv/bin/librelane")
        with self.assertRaisesRegex(InstallError, "not found on --tools: magic, sta"):
            init_toolchain(self.tmp / "a.toml", librelane, root, [str(self._tools(("magic", "sta")))])
        shutil.rmtree(self.tmp / "tools")
        init_toolchain(self.tmp / "b.toml", librelane, root, [str(self._tools(("vvp",)))])
        self.assertNotIn("simulator", tomllib.loads((self.tmp / "b.toml").read_text()))

    @POSIX_ONLY
    def test_toolchain_init_rejects_a_checkout_at_another_commit(self):
        other = self.tmp / "other"
        shutil.copytree(self.tmp / "remote", other)
        librelane = _executable(self.tmp / "venv/bin/librelane")
        with self.assertRaisesRegex(InstallError, "expected"):
            init_toolchain(self.tmp / "c.toml", librelane, other, [str(self._tools())])

    def test_cli_pdk_install_and_list(self):
        self.assertEqual(main(["pdk", "install", "ihp-sg13g2", "--prefix", str(self.tmp / "p")]), 0)
        self.assertEqual(main(["pdk", "install", "nope", "--prefix", str(self.tmp / "p")]), 2)
        self.assertEqual(main(["pdk", "list"]), 0)


class ToolchainDefaultTests(unittest.TestCase):
    def test_build_needs_a_toolchain_from_the_flag_or_environment(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CHIPFLOW_TOOLCHAIN", None)
            with self.assertRaises(SystemExit) as raised, mock.patch("sys.stderr"):
                main(["build", "projects/x/chip.toml"])
            self.assertEqual(raised.exception.code, 2)


class PinTests(unittest.TestCase):
    def test_flake_and_installer_pin_the_same_pdk_commit_as_the_example(self):
        repo = Path(__file__).resolve().parents[3]
        example = repo / "toolchains/librelane-ihp.example.toml"
        if not example.is_file():
            self.skipTest("repository files not present")
        pinned = tomllib.loads(example.read_text())["pdk"]["commit"]
        self.assertEqual(install.PDKS["ihp-sg13g2"].commit, pinned)
        lock = (repo / "nix/flake.lock").read_text()
        self.assertIn('"rev": "1e69be93f90631933f1b6cb823bc985c152d2575"', lock)
        self.assertIn("--hash=sha256:", (repo / "nix/librelane-requirements.txt").read_text())
        self.assertIn("librelane==3.0.19", (repo / "nix/librelane-requirements.txt").read_text())


if __name__ == "__main__":
    unittest.main()
