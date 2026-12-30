"""Tests for physical.hold_margin_ns on scl_c1d and rejection on librelane."""

from __future__ import annotations

import scl_standin  # noqa: F401  (sets the stand-in SCL profile)
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from chipauto.config import ConfigError, load_project
from chipauto.targets.librelane.project import ProjectError as LibreLaneProjectError
from chipauto.targets.librelane.project import load_project as load_librelane_project


SCL_CHIP = """schema_version = 1
[project]
name = "hold_demo"
top = "top"
sources = ["rtl/top.v"]
[technology]
id = "scl_c1d"
frame = "scl-c1d-2mm"
profile_version = "0.1.0"
top_cell = "DEV_TOP"
mode = "development"
development_identifiers = true
[clock]
port = "clk"
period_ns = 100.0
waveform_ns = [0.0, 50.0]
transition_ns = 1.0
uncertainty_ns = 0.0
[reset]
port = "rst"
kind = "synchronous"
active = "high"
[io]
corners = ["min", "typ", "max"]
inputs = [{ port = "rst", min_ns = 1.0, max_ns = 2.0 }]
outputs = [{ port = "out_a", min_ns = 1.0, max_ns = 3.0, load_pf = 10.0 }]
[pads]
mapping = "pads.toml"
[build]
root = "builds"
seed = 1
threads = 1
timeout_seconds = 60
[verification]
required_checks = ["demo.behavior"]
"""

LL_CHIP = """schema_version = 1
[project]
name = "ll_demo"
top = "top"
sources = ["rtl/top.v"]
[technology]
id = "librelane"
pdk = "ihp-sg13g2"
mode = "development"
[clock]
port = "clk"
period_ns = 20.0
transition_ns = 0.1
uncertainty_ns = 0.1
[reset]
port = "rst"
kind = "synchronous"
active = "high"
[io]
input_transition_ns = 0.1
inputs = [{ port = "rst", min_ns = 0.1, max_ns = 1.0 }]
outputs = [{ port = "out_a", min_ns = 0.1, max_ns = 1.0, load_pf = 0.05 }]
[floorplan]
die_um = [100.0, 100.0]
target_density_pct = 50.0
[build]
root = "builds"
timeout_seconds = 60
[physical]
hold_margin_ns = 0.25
"""


def _resolved_sha(project) -> str:
    payload = json.dumps(project.to_dict(), sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


class HoldMarginTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="chipauto hold ")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "rtl").mkdir()
        (self.root / "rtl/top.v").write_text("module top; endmodule\n", encoding="utf-8")
        (self.root / "pads.toml").write_text(
            'schema_version = 1\nframe = "scl-c1d-2mm"\nprofile_version = "0.1.0"\n',
            encoding="utf-8",
        )
        self.chip = self.root / "chip.toml"

    def test_config_default_bounds_and_invalid_types(self) -> None:
        self.chip.write_text(SCL_CHIP, encoding="utf-8")
        self.assertEqual(load_project(self.chip).physical.hold_margin_ns, 0.5)

        for raw, expected in (("0", 0.0), ("0.0", 0.0), ("0.25", 0.25), ("1", 1.0), ("10", 10.0), ("10.0", 10.0)):
            with self.subTest(valid=raw):
                self.chip.write_text(SCL_CHIP + f"[physical]\nhold_margin_ns = {raw}\n", encoding="utf-8")
                self.assertEqual(load_project(self.chip).physical.hold_margin_ns, expected)

        for raw in ("-0.1", "-1", "10.01", "11", "true", "false", '"0.5"', "nan", "inf"):
            with self.subTest(invalid=raw):
                self.chip.write_text(SCL_CHIP + f"[physical]\nhold_margin_ns = {raw}\n", encoding="utf-8")
                with self.assertRaisesRegex(ConfigError, r"physical\.hold_margin_ns"):
                    load_project(self.chip)

    def test_resolved_project_and_hash_include_hold_margin_ns(self) -> None:
        self.chip.write_text(SCL_CHIP, encoding="utf-8")
        default_proj = load_project(self.chip)
        self.assertEqual(default_proj.to_dict()["physical"]["hold_margin_ns"], 0.5)

        self.chip.write_text(SCL_CHIP + "[physical]\nhold_margin_ns = 1.25\n", encoding="utf-8")
        custom_proj = load_project(self.chip)
        self.assertEqual(custom_proj.to_dict()["physical"]["hold_margin_ns"], 1.25)
        self.assertNotEqual(_resolved_sha(default_proj), _resolved_sha(custom_proj))

    def test_librelane_rejects_hold_margin_ns(self) -> None:
        ll = self.root / "ll.toml"
        ll.write_text(LL_CHIP, encoding="utf-8")
        with self.assertRaisesRegex(LibreLaneProjectError, r"physical\.hold_margin_ns.*scl_c1d"):
            load_librelane_project(ll)

    def test_input_hold_margin_ns_default_bounds_hash_and_librelane_rejection(self) -> None:
        self.chip.write_text(SCL_CHIP, encoding="utf-8")
        default_proj = load_project(self.chip)
        self.assertEqual(default_proj.physical.input_hold_margin_ns, 3.0)
        self.assertEqual(default_proj.to_dict()["physical"]["input_hold_margin_ns"], 3.0)

        for raw, expected in (("0", 0.0), ("0.0", 0.0), ("1.5", 1.5), ("3", 3.0), ("20", 20.0), ("20.0", 20.0)):
            with self.subTest(valid=raw):
                self.chip.write_text(SCL_CHIP + f"[physical]\ninput_hold_margin_ns = {raw}\n", encoding="utf-8")
                self.assertEqual(load_project(self.chip).physical.input_hold_margin_ns, expected)

        for raw in ("-0.1", "-1", "20.01", "21", "true", "false", '"3.0"', "nan", "inf"):
            with self.subTest(invalid=raw):
                self.chip.write_text(SCL_CHIP + f"[physical]\ninput_hold_margin_ns = {raw}\n", encoding="utf-8")
                with self.assertRaisesRegex(ConfigError, r"physical\.input_hold_margin_ns"):
                    load_project(self.chip)

        self.chip.write_text(SCL_CHIP + "[physical]\ninput_hold_margin_ns = 4.5\n", encoding="utf-8")
        custom_proj = load_project(self.chip)
        self.assertEqual(custom_proj.to_dict()["physical"]["input_hold_margin_ns"], 4.5)
        self.assertNotEqual(_resolved_sha(default_proj), _resolved_sha(custom_proj))

        ll = self.root / "ll_input.toml"
        ll.write_text(LL_CHIP.replace("hold_margin_ns = 0.25", "input_hold_margin_ns = 2.0"), encoding="utf-8")
        with self.assertRaisesRegex(LibreLaneProjectError, r"physical\.input_hold_margin_ns.*scl_c1d"):
            load_librelane_project(ll)


if __name__ == "__main__":
    unittest.main()
