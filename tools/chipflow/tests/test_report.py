"""chipflow report on hand-made runs: verdicts, problems first, timing, hash verification and run lookup."""
from __future__ import annotations

import scl_standin  # noqa: F401  (sets the stand-in SCL profile)
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from chipflow.cli import main
from chipflow.report import ReportError, build_report, find_run, render_html, render_markdown, render_text


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def make_run(project: Path, name: str, exit_code: int, setup_s: float = 5e-9, extra_required=()) -> Path:
    run = project / "builds" / name
    (run / "stages/signoff/slow").mkdir(parents=True)
    (run / "artifacts").mkdir()
    gds = run / "artifacts/chip.gds"
    gds.write_bytes(b"gds")
    summary = run / "stages/signoff/slow/summary.txt"
    summary.write_text(f"clock clk 10.000000\nsetup_ws_s {setup_s}\nhold_ws_s 2e-10\nsetup_vio {0 if setup_s >= 0 else 3}\nhold_vio 0\n")
    setup_status = "PASS" if setup_s >= 0 else "FAIL"
    result = {
        "schema_version": 1, "kind": "build", "target": "librelane", "pdk": "ihp-sg13g2", "exit_code": exit_code,
        "cancelled": False, "chipflow": "test", "signoff_ready": False,
        "started": "2026-12-19T00:00:00+00:00", "finished": "2026-12-19T00:01:15+00:00",
        "required_checks": ["drc", "timing_setup", *extra_required],
        "signoff_blockers": ["development mode: no submission bundle"],
        "stages": [
            {"id": "flow", "status": "succeeded", "artifacts": [{"path": "artifacts/chip.gds", "sha256": _sha(gds)}],
             "checks": [{"id": "drc", "status": "PASS", "message": "0 <markers>", "evidence": []}], "failed_ancestors": []},
            {"id": "signoff", "status": "failed" if setup_status == "FAIL" else "succeeded", "artifacts": [],
             "checks": [{"id": "timing_setup", "status": setup_status, "message": "worst slack",
                         "evidence": [{"path": "stages/signoff/slow/summary.txt", "sha256": _sha(summary)}]},
                        {"id": "timing_crosscheck", "status": "WARN", "message": "differs by 20 ps", "evidence": []}],
             "failed_ancestors": []},
        ],
    }
    (run / "result.json").write_text(json.dumps(result))
    (run / "resolved-project.json").write_text(json.dumps({"name": "demo", "top": "demo", "manual_items": ["Check the I/O delays."]}))
    return run


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.project = self.tmp / "demo"
        self.project.mkdir()
        (self.project / "chip.toml").write_text('[build]\nroot = "builds"\n')

    def test_pass_run_text(self):
        run = make_run(self.project, "run-1", 0)
        report = build_report(run)
        text = render_text(report)
        self.assertTrue(text.startswith("demo: PASS (exit 0), every required check passed. Required checks: 2 PASS."))
        self.assertRegex(text, r"Fmax estimate +200.0 MHz")
        self.assertIn("WARN     timing_crosscheck", text)  # WARNs are listed even when not required
        self.assertIn("Check the I/O delays.", text)
        self.assertRegex(text, r"Duration +75 s")

    def test_failures_come_first_and_missing_required_checks_count(self):
        run = make_run(self.project, "run-1", 1, setup_s=-3e-10, extra_required=("routed_tests",))
        report = build_report(run)
        self.assertEqual([p["id"] for p in report.problems], ["timing_setup", "routed_tests", "timing_crosscheck"])
        text = render_text(report)
        self.assertIn("FAIL (exit 1)", text)
        self.assertIn("1 FAIL, 1 NOT RUN, 1 PASS", text)
        self.assertIn("no stage produced this required check", text)

    def test_markdown_and_html_escape(self):
        run = make_run(self.project, "run-1", 2)
        report = build_report(run)
        md = render_markdown(report)
        self.assertIn("# demo: INCOMPLETE", md)
        self.assertIn("| Corner | Setup slack (ns)", md)
        page = render_html(report)
        self.assertIn("0 &lt;markers&gt;", page)
        self.assertNotIn("0 <markers>", page)
        self.assertTrue(page.startswith("<!DOCTYPE html>"))

    def test_verify_finds_changed_evidence(self):
        run = make_run(self.project, "run-1", 0)
        self.assertEqual(build_report(run, verify=True).changed, [])
        (run / "stages/signoff/slow/summary.txt").write_text("edited\n")
        self.assertEqual(build_report(run, verify=True).changed, ["stages/signoff/slow/summary.txt"])
        self.assertEqual(main(["report", str(run), "--verify"]), 2)

    def test_find_run_from_project_chip_or_result(self):
        make_run(self.project, "run-20261219T000000Z-a", 0)
        newest = make_run(self.project, "run-20261219T010000Z-b", 1)
        (self.project / "builds/run-20261219T020000Z-c").mkdir()  # unfinished: no result.json
        self.assertEqual(find_run(self.project), newest)
        self.assertEqual(find_run(self.project / "chip.toml"), newest)
        self.assertEqual(find_run(newest / "result.json"), newest)
        with self.assertRaises(ReportError):
            find_run(self.tmp)

    def test_cli_writes_files_and_exit_code(self):
        make_run(self.project, "run-1", 1, setup_s=-1e-10)
        out = self.tmp / "r.html"
        self.assertEqual(main(["report", str(self.project), "--format", "html", "--out", str(out)]), 0)
        self.assertIn("FAIL", out.read_text())
        self.assertEqual(main(["report", str(self.project), "--exit-code", "--out", str(self.tmp / "r.txt")]), 1)
        self.assertEqual(main(["report", str(self.tmp / "nothing")]), 2)


if __name__ == "__main__":
    unittest.main()
