"""Verdict regression tests for assembly, pnr, and synthesis stages."""
from __future__ import annotations

import scl_standin  # noqa: F401
import json
from pathlib import Path
import tempfile
import unittest

from chipauto.cli import snapshot_project
from chipauto.config import load_project
from chipauto.runner.execution import CommandResult, sha256_file
from chipauto.runner.results import CheckStatus
from chipauto.targets.scl_c1d.profile import load_profile
from chipauto.targets.scl_c1d.stages import assembly, pnr, synthesis
from chipauto.toolchain import Tool, Toolchain


def _cmd(rc: int = 0) -> CommandResult:
    return CommandResult(("x",), ".", rc, False, False, None, "", "", "2026-01-01T00:00:00Z", 0.1)


def _make_project(root: Path):
    (root / "top.v").write_text("module top(input clk, input rst, output out1); endmodule\n", encoding="utf-8")
    (root / "pads.toml").write_text("schema_version = 1\n", encoding="utf-8")
    (root / "chip.toml").write_text(
        'schema_version = 1\n[project]\nname = "t"\ntop = "top"\nsources = ["top.v"]\n'
        '[technology]\nid = "scl_c1d"\nframe = "scl-c1d-2mm"\nprofile_version = "0.1.0"\n'
        'top_cell = "OS0000"\nmode = "development"\ndevelopment_identifiers = true\n'
        '[clock]\nport = "clk"\nperiod_ns = 100.0\nwaveform_ns = [0.0, 50.0]\n'
        'transition_ns = 2.5\nuncertainty_ns = 0.0\n'
        '[reset]\nport = "rst"\nkind = "synchronous"\nactive = "high"\n'
        '[io]\ncorners = ["min", "typ", "max"]\n'
        'inputs = [{ port = "rst", min_ns = 0.0, max_ns = 0.0 }]\n'
        'outputs = [{ port = "out1", min_ns = 0.0, max_ns = 0.0, load_pf = 30.0 }]\n'
        '[pads]\nmapping = "pads.toml"\n'
        '[build]\nroot = "builds"\nseed = 1\nthreads = 1\ntimeout_seconds = 30\n'
        '[verification]\nrequired_checks = []\n',
        encoding="utf-8",
    )
    return load_project(root / "chip.toml")


def _make_toolchain(root: Path) -> Toolchain:
    exe = root / "tool.py"
    exe.write_text("pass\n", encoding="utf-8")
    h = sha256_file(exe)
    return Toolchain(root / "tc.toml", tuple(Tool(n, exe, ("-V",), n, h) for n in ("yosys", "openroad")), root, (), {}, {})


class StageVerdictTests(unittest.TestCase):
    def test_assembly_rejects_empty_evidence_corrupt_json_and_contradictory_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proj, tc, run = _make_project(root), _make_toolchain(root), root / "run"
            st = run / "stages" / "assembly"
            st.mkdir(parents=True)
            for name in ("routed.def", "routed.v", "floorplan.json", "frame.gds", "core.gds", "OS0000.gds", "OS0000.cdl"):
                (st / name).write_text("x", encoding="utf-8")
            spec = assembly.assembly_stage(proj, load_profile(), tc, run)

            # Zero cells / zero checked points -> NOT RUN
            (st / "assemble.json").write_text(json.dumps({"cells": 0, "fillers": 0, "swapped": []}), encoding="utf-8")
            (st / "power_connect.json").write_text(json.dumps({"checked": 0, "ok": True, "problems": []}), encoding="utf-8")
            a = spec.assess(st, _cmd(0), ())
            self.assertEqual([c.status for c in a.checks], [CheckStatus.NOT_RUN, CheckStatus.NOT_RUN])
            self.assertEqual(a.failure_kind, "infrastructure")

            # Nonzero exit with passing summary -> NOT RUN
            (st / "assemble.json").write_text(json.dumps({"cells": 3, "fillers": 1, "swapped": []}), encoding="utf-8")
            (st / "power_connect.json").write_text(json.dumps({"checked": 10, "ok": True, "problems": []}), encoding="utf-8")
            a = spec.assess(st, _cmd(1), ())
            self.assertEqual({c.status for c in a.checks}, {CheckStatus.NOT_RUN})
            self.assertEqual(a.failure_kind, "infrastructure")

            # Real power defect exiting 1 stays FAIL / design
            (st / "power_connect.json").write_text(json.dumps({"checked": 10, "ok": False, "problems": ["open rail"]}), encoding="utf-8")
            a = spec.assess(st, _cmd(1), ())
            by_id = {c.id: c.status for c in a.checks}
            self.assertEqual(by_id, {"assembly": CheckStatus.PASS, "power_connectivity": CheckStatus.FAIL})
            self.assertEqual(a.failure_kind, "design")

            # Corrupt JSON returns NOT RUN instead of raising
            (st / "power_connect.json").write_text("{trunc", encoding="utf-8")
            a = spec.assess(st, _cmd(0), ())
            self.assertEqual({c.status for c in a.checks}, {CheckStatus.NOT_RUN})
            self.assertEqual(a.failure_kind, "infrastructure")

    def test_pnr_distinguishes_placement_crash_from_routing_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proj, tc, run = _make_project(root), _make_toolchain(root), root / "run"
            st = run / "stages" / "pnr"
            st.mkdir(parents=True)
            for name in ("mapped.v", "tech.lef", "cells.lef", "floorplan.json", "impl.sdc"):
                (st / name).write_text("x", encoding="utf-8")
            spec = pnr.pnr_stage(proj, load_profile(), tc, run)

            # Nonzero exit with succeeded=true -> NOT RUN
            (st / "route_summary.json").write_text(
                json.dumps({"succeeded": True, "phase": "routing", "router_violations": 0, "unexpected_overlaps": 0, "attempts_run": 1}),
                encoding="utf-8",
            )
            a = spec.assess(st, _cmd(1), ())
            self.assertEqual({c.status for c in a.checks}, {CheckStatus.NOT_RUN})
            self.assertEqual(a.failure_kind, "infrastructure")

            # Placement crash -> NOT RUN / infrastructure
            (st / "route_summary.json").write_text(
                json.dumps({"succeeded": False, "phase": "placement", "error": "OpenROAD placement failed", "attempts": 0}),
                encoding="utf-8",
            )
            a = spec.assess(st, _cmd(1), ())
            self.assertEqual({c.status for c in a.checks}, {CheckStatus.NOT_RUN})
            self.assertEqual(a.failure_kind, "infrastructure")

            # Router ran out of attempts with violations -> stays FAIL / design
            (st / "route_summary.json").write_text(
                json.dumps({"succeeded": False, "phase": "routing", "router_violations": 5, "unexpected_overlaps": 0, "attempts_run": 3}),
                encoding="utf-8",
            )
            a = spec.assess(st, _cmd(1), ())
            by_id = {c.id: c.status for c in a.checks}
            self.assertEqual(by_id, {"routing": CheckStatus.FAIL, "routing_overlap": CheckStatus.PASS})
            self.assertEqual(a.failure_kind, "design")

    def test_synthesis_classifies_oom_as_infrastructure_and_rtl_error_as_configuration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proj, tc, run = _make_project(root), _make_toolchain(root), root / "run"
            run.mkdir()
            (run / "resolved-project.json").write_text("{}", encoding="utf-8")
            snapshot_project(proj, run)
            st = run / "stages" / "synthesis"
            st.mkdir(parents=True)
            spec = synthesis.synthesis_stage(proj, load_profile(), tc, run)

            (st / "syn.log").write_text("ERROR: Out of memory\n", encoding="utf-8")
            a = spec.assess(st, _cmd(1), ())
            self.assertEqual(a.checks[0].status, CheckStatus.NOT_RUN)
            self.assertEqual(a.failure_kind, "infrastructure")

            (st / "syn.log").write_text("ERROR: Module top syntax error\n", encoding="utf-8")
            a = spec.assess(st, _cmd(1), ())
            self.assertEqual(a.checks[0].status, CheckStatus.FAIL)
            self.assertEqual(a.failure_kind, "configuration")


if __name__ == "__main__":
    unittest.main()
