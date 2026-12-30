"""The open processes: pinned releases, toolchain tables, signoff corners and what a build adds per process."""
from __future__ import annotations

import scl_standin  # noqa: F401  (sets the stand-in SCL profile)
import hashlib
import io
import os
from pathlib import Path
import shutil
import tarfile
import tempfile
import unittest
from unittest import mock

from chipauto import install
from chipauto.cli import main
from chipauto.guide import create_project, example_spec
from chipauto.install import InstallError, check_pdk, install_pdk, register_pdk, remove_tree
from chipauto.scaffold import ScaffoldError, init_project
from chipauto.signoff.sta import complete_corners
from chipauto.targets.librelane.pdks import PDKS, PROCESSES, PdkSource, ReleaseSource, config_file, tree_digest
from chipauto.targets.librelane.project import ProjectError, load_project
from chipauto.targets.librelane.toolchain import ToolchainError, fingerprint, load_toolchain

REPO = Path(__file__).resolve().parents[3]
FILES = {"sky130A/libs.tech/openlane/config.tcl": b"set x 1\n", "sky130A/libs.ref/a.v": b"module a; endmodule\n",
         "sky130B/libs.ref/b.v": b"other variant\n"}


def _zstd() -> bool:
    try:
        import compression.zstd  # noqa: F401
    except ImportError:
        return shutil.which("zstd") is not None
    return True


def _compress(data: bytes) -> bytes:
    try:
        from compression import zstd
    except ImportError:
        import subprocess
        return subprocess.run(["zstd", "-cq"], input=data, capture_output=True, check=True).stdout
    return zstd.compress(data)


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(remove_tree, self.tmp)

    def toolchain(self, extra: str = "") -> Path:
        root = self.tmp / "ihp-sg13g2-aaaaaaaaaaaa"
        path = self.tmp / "tc.toml"
        path.write_text('schema_version = 1\nkind = "librelane"\n[librelane]\n'
                        f"executable = '{self.tmp / 'librelane'}'\nversion = \"3.0.19\"\n"
                        f"[pdk]\nroot = '{root}'\ncommit = \"{'a' * 40}\"\n[environment]\npath = ['{self.tmp}']\n" + extra)
        return path


@unittest.skipUnless(_zstd(), "needs Python 3.14 or the zstd program")
class ReleaseInstallTests(Case):
    def setUp(self):
        super().setUp()
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w") as tar:
            for name, data in FILES.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        remote = self.tmp / "remote"
        remote.mkdir()
        packed = _compress(raw.getvalue())
        (remote / "common.tar.zst").write_bytes(packed)
        tree = self.tmp / "tree"
        for name, data in FILES.items():
            (tree / name).parent.mkdir(parents=True, exist_ok=True)
            (tree / name).write_bytes(data)
        self.source = ReleaseSource("sky130A", remote.as_uri(), "b" * 40, "test", tree_digest(tree / "sky130A"),
                                    (("common.tar.zst", hashlib.sha256(packed).hexdigest()),))
        self.use(self.source)

    def use(self, source: ReleaseSource) -> None:
        patcher = mock.patch.dict(install.PDKS, {"sky130A": source})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_installs_only_the_wanted_variant_and_is_idempotent(self):
        logs = []
        root = install_pdk("sky130A", self.tmp / "pdks", log=logs.append)
        self.assertEqual(root.name, "sky130A-" + "b" * 12)
        self.assertEqual(sorted(p.name for p in root.iterdir()), ["sky130A"])
        self.assertEqual(config_file(root, "sky130A"), root / "sky130A/libs.tech/openlane/config.tcl")
        self.assertEqual(install_pdk("sky130A", self.tmp / "pdks", log=logs.append), root)
        self.assertIn("already installed", logs[-1])

    def test_wrong_archive_or_tree_hash_installs_nothing(self):
        for change, message in (({"archives": (("common.tar.zst", "0" * 64),)}, "SHA-256"), ({"tree_sha256": "0" * 64}, "differs")):
            with self.subTest(message=message):
                self.use(ReleaseSource(**{**self.source.__dict__, **change}))
                with self.assertRaisesRegex(InstallError, message):
                    install_pdk("sky130A", self.tmp / "pdks", log=lambda _: None)
                self.assertFalse((self.tmp / "pdks" / self.source.directory).exists())

    def test_every_kind_of_change_to_an_installed_tree_is_seen(self):
        root = install_pdk("sky130A", self.tmp / "pdks", log=lambda _: None)
        model = root / "sky130A/libs.ref/a.v"
        for change, undo in ((lambda: model.write_bytes(b"x"), lambda: model.write_bytes(FILES["sky130A/libs.ref/a.v"])),
                             (lambda: (root / "sky130A/new").write_bytes(b""), lambda: (root / "sky130A/new").unlink()),
                             (model.unlink, lambda: None)):
            self.assertEqual(check_pdk(root, self.source), [])
            change()
            self.assertIn("differs from the pinned release", check_pdk(root, self.source)[0])
            undo()

    def test_cli_install_adds_the_pdk_to_the_toolchain_file_once(self):
        path = self.toolchain()
        for _ in range(2):
            self.assertEqual(main(["pdk", "install", "sky130A", "--prefix", str(self.tmp / "p"), "--toolchain", str(path)]), 0)
        toolchain = load_toolchain(path)
        root = self.tmp / "p" / self.source.directory
        self.assertEqual(toolchain.more_pdks, {"sky130A": (root, "b" * 40)})
        self.assertEqual((toolchain.for_pdk("sky130A").pdk_root, toolchain.for_pdk("ihp-sg13g2").pdk_root),
                         (root, toolchain.pdk_root))
        with self.assertRaisesRegex(InstallError, "already has sky130A"):
            register_pdk(path, "sky130A", self.tmp / "elsewhere")

    def test_fingerprint_reports_a_changed_release_and_a_missing_one(self):
        root = install_pdk("sky130A", self.tmp / "pdks", log=lambda _: None)
        path = self.toolchain(f"[pdks.sky130A]\nroot = '{root}'\ncommit = \"{'b' * 40}\"\n")
        toolchain = load_toolchain(path).for_pdk("sky130A")
        pdk_errors = lambda name: [e for e in fingerprint(toolchain, name)["errors"] if "PDK" in e]  # noqa: E731
        with mock.patch.dict(PDKS, {"sky130A": self.source}):
            self.assertEqual(pdk_errors("sky130A"), [])
            (root / "sky130A/libs.ref/a.v").write_bytes(b"changed")
            self.assertIn("differ from the pinned release", pdk_errors("sky130A")[0])
            self.assertIn("chipauto pdk install gf180mcuD", pdk_errors("gf180mcuD")[0])


class CheckoutWithoutGitTests(Case):
    def test_a_git_pdk_without_its_history_is_checked_by_digest(self):
        root = self.tmp / "ihp"
        config = root / "ihp-sg13g2/libs.tech/librelane/config.tcl"
        config.parent.mkdir(parents=True)
        config.write_text("set x 1\n")
        source = PdkSource("ihp-sg13g2", "unused", "c" * 40, "test", tree_digest(root / "ihp-sg13g2"))
        self.assertEqual(check_pdk(root, source), [])
        config.write_text("set x 2\n")
        self.assertIn("differs from the pinned release", check_pdk(root, source)[0])
        self.assertTrue(PDKS["ihp-sg13g2"].tree_sha256)


class InitTests(Case):
    def test_init_and_spec_write_the_chosen_process(self):
        for pdk, process in PROCESSES.items():
            folder = self.tmp / pdk
            self.assertEqual(main(["init", str(folder), "--target", "librelane", "--pdk", pdk, "--name", "demo"]), 0)
            project = load_project(folder / "chip.toml")
            self.assertEqual((project.pdk, project.scl), (pdk, process.scl))
            self.assertEqual({o.load_pf for o in project.outputs}, {process.load_pf})
            made = create_project(example_spec("librelane"), self.tmp / f"spec-{pdk}", pdk=pdk)
            self.assertEqual(load_project(Path(made["project"]) / "chip.toml").pdk, pdk)

    def test_the_installation_chooses_the_default_process(self):
        with mock.patch.dict(os.environ, {"CHIPAUTO_PDK": "sky130A"}):
            self.assertEqual(main(["init", str(self.tmp / "a"), "--target", "librelane"]), 0)
        self.assertEqual(load_project(self.tmp / "a/chip.toml").pdk, "sky130A")
        with mock.patch.dict(os.environ, {"CHIPAUTO_PDK": "nope"}), self.assertRaises(SystemExit):
            main(["init", str(self.tmp / "b"), "--target", "librelane"])

    def test_unknown_process_writes_nothing(self):
        with self.assertRaisesRegex(ScaffoldError, "unknown open PDK"):
            init_project(self.tmp / "x", "librelane", pdk="sky999")
        self.assertFalse((self.tmp / "x").exists())


class ToolchainTableTests(Case):
    def test_bad_pdks_tables_are_refused(self):
        for extra, message in (("[pdks.sky130A]\nroot = 'relative'\ncommit = \"" + "b" * 40 + '"\n', "absolute"),
                               ("[pdks.sky130A]\nroot = '" + str(self.tmp) + "'\ncommit = \"main\"\n", "40-character"),
                               ("[pdks.sky130A]\nroot = '" + str(self.tmp) + "'\n", "missing keys")):
            with self.subTest(message=message), self.assertRaisesRegex(ToolchainError, message):
                load_toolchain(self.toolchain(extra))


class PrivateDataTests(unittest.TestCase):
    @unittest.skipUnless((REPO / ".dockerignore").is_file(), "repository files not present")
    def test_a_private_scl_profile_in_the_tree_stays_out_of_packages_and_images(self):
        rule = "scl_c1d/profile*.toml"
        self.assertIn("tools/chipauto/chipauto/targets/" + rule, (REPO / ".dockerignore").read_text().splitlines())
        self.assertIn("targets/" + rule, (REPO / "tools/chipauto/pyproject.toml").read_text())


class ProcessTests(unittest.TestCase):
    def test_every_process_is_pinned_and_signs_off_at_unique_corners(self):
        self.assertEqual(set(PROCESSES), set(PDKS))
        for name, process in PROCESSES.items():
            with self.subTest(pdk=name):
                self.assertTrue(complete_corners(process.primary))
                self.assertEqual(len({c.name for c in process.corners}), len(process.corners))
                self.assertGreater(process.drc_categories, 100)
                self.assertRegex(PDKS[name].commit, r"\A[0-9a-f]{40}\Z")
                for archive, digest in getattr(PDKS[name], "archives", ()):
                    self.assertRegex(digest, r"\A[0-9a-f]{64}\Z", archive)
        for name in ("sky130A", "gf180mcuD"):  # three libraries at three extraction corners
            self.assertEqual(len({(c.library, c.rc) for c in PROCESSES[name].corners}), 9)
            self.assertEqual(PROCESSES[name].rc_corners[:3], ("min", "nom", "max"))

    @unittest.skipUnless((REPO / "projects/counter-ihp").is_dir(), "repository files not present")
    def test_reference_projects_differ_only_in_their_chip_toml(self):
        for design in ("counter", "pwm"):
            base = REPO / f"projects/{design}-ihp"
            for pdk, suffix in (("sky130A", "sky130"), ("gf180mcuD", "gf180")):
                folder = REPO / f"projects/{design}-{suffix}"
                project = load_project(folder / "chip.toml")
                self.assertEqual((project.pdk, project.name), (pdk, f"{design}-{suffix}"))
                self.assertEqual(project.qualified_pdk, PROCESSES[pdk].qualified)
                for path in [p for kind in ("rtl", "tb") for p in (base / kind).rglob("*") if p.is_file()]:
                    twin = folder / path.relative_to(base)
                    self.assertEqual(twin.read_text(), path.read_text(), twin)

    @unittest.skipUnless((REPO / "projects/counter-gf180").is_dir(), "repository files not present")
    def test_gf180_build_switches_on_the_full_drc_deck(self):
        config = PROCESSES["gf180mcuD"].config
        self.assertIn("gf180mcu.drc", config["KLAYOUT_DRC_RUNSET"])
        for group in ("feol", "beol", "offgrid", "conn_drc"):
            self.assertEqual(config["KLAYOUT_DRC_DEFINES"][group], "true")

    @unittest.skipUnless((REPO / "projects/counter-sky130").is_dir(), "repository files not present")
    def test_another_cell_library_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "p"
            shutil.copytree(REPO / "projects/counter-sky130", copy, ignore=shutil.ignore_patterns("builds"))
            chip = copy / "chip.toml"
            chip.write_text(chip.read_text().replace("sky130_fd_sc_hd", "sky130_fd_sc_hs"))
            with self.assertRaisesRegex(ProjectError, "signed off with sky130_fd_sc_hd only"):
                load_project(chip)


if __name__ == "__main__":
    unittest.main()
