"""chipauto report on hand-made runs: verdicts, problems first, timing, hash verification and run lookup."""
from __future__ import annotations

import scl_standin  # noqa: F401  (sets the stand-in SCL profile)
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from chipauto.cli import main
from chipauto.report import ReportError, _facts, build_report, find_run, render_html, render_json, render_markdown, render_text


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def make_run(project: Path, name: str, exit_code: int, setup_s: float = 5e-9, extra_required=()) -> Path:
    run = project / "builds" / name
    (run / "stages/signoff/slow").mkdir(parents=True)
    (run / "artifacts").mkdir()
    gds = run / "artifacts/chip.gds"
    gds.write_bytes(b"gds")
    summary = run / "stages/signoff/slow/summary.txt"
    summary.write_text(f"clock clk 10.000000\nsetup_ws_s {setup_s}\nhold_ws_s 2e-10\nsetup_vio {0 if setup_s >= 0 else 3}\nhold_vio 0\ndone 1\n")
    setup_status = "PASS" if setup_s >= 0 else "FAIL"
    gds_art = {"path": "artifacts/chip.gds", "sha256": _sha(gds)}
    result = {
        "schema_version": 1, "kind": "build", "target": "librelane", "pdk": "ihp-sg13g2", "exit_code": exit_code,
        "cancelled": False, "chipauto": "test", "signoff_ready": False,
        "started": "2026-12-19T00:00:00+00:00", "finished": "2026-12-19T00:01:15+00:00",
        "required_checks": ["drc", "timing_setup", *extra_required],
        "signoff_blockers": ["development mode: no submission bundle"],
        "stages": [
            {"id": "flow", "status": "succeeded", "artifacts": [gds_art],
             "checks": [{"id": "drc", "status": "PASS", "message": "0 <markers>", "evidence": [gds_art]}], "failed_ancestors": []},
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

    def test_run_facts_come_from_the_run_manifest_when_the_result_lacks_them(self):
        run = make_run(self.project, "run-1", 0)
        result = json.loads((run / "result.json").read_text(encoding="utf-8"))
        for key in ("started", "finished", "chipauto"):
            result.pop(key, None)
        (run / "result.json").write_text(json.dumps(result), encoding="utf-8")
        facts = dict(_facts(build_report(run)))
        self.assertEqual((facts["Started"], facts["Duration"], facts["chipauto"]), ("unknown",) * 3)
        (run / "run-manifest.json").write_text(json.dumps({
            "start_time": "2026-12-28T08:00:00.5+00:00", "end_time": "2026-12-28T08:01:15.5+00:00",
            "chipauto_version": "1.2.3"}), encoding="utf-8")
        facts = dict(_facts(build_report(run)))
        self.assertEqual((facts["Started"], facts["Duration"], facts["chipauto"]),
                         ("2026-12-28 08:00:00 UTC", "75 s", "1.2.3"))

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

    def test_cli_report_refuses_evidence_overwrite_and_verify_integrity(self):
        run = make_run(self.project, "run-safe", 0)
        self.assertEqual(main(["report", str(run), "--out", str(run / "result.json")]), 2)
        self.assertEqual(json.loads((run / "result.json").read_text())["exit_code"], 0)
        # Integrity failure with intact file hashes still exits 2 under --verify
        data = json.loads((run / "result.json").read_text())
        data["signoff_ready"] = True
        (run / "result.json").write_text(json.dumps(data))
        self.assertEqual(main(["report", str(run), "--verify"]), 2)

    def test_tampered_exit_code_and_signoff_ready_cannot_report_pass(self):
        run = make_run(self.project, "run-1", 0, setup_s=-2e-10)  # timing_setup is FAIL, exit_code edited to 0
        report = build_report(run)
        self.assertEqual(report.exit_code, 2)
        self.assertEqual(report.verdict, "INCOMPLETE")
        self.assertTrue(report.integrity_problems)

        run2 = make_run(self.project, "run-2", 0)
        data = json.loads((run2 / "result.json").read_text())
        data["signoff_ready"] = True
        (run2 / "result.json").write_text(json.dumps(data))
        report2 = build_report(run2)
        self.assertEqual(report2.exit_code, 2)
        self.assertTrue(any("signoff_ready" in p for p in report2.integrity_problems))

    def test_execution_json_cancelled_or_incomplete_contradicts_pass(self):
        run = make_run(self.project, "run-1", 0)
        (run / "execution.json").write_text(json.dumps({"stages": [], "cancelled": True, "complete": False}))
        report = build_report(run)
        self.assertEqual(report.exit_code, 2)
        self.assertTrue(report.integrity_problems)

        run2 = make_run(self.project, "run-2", 0)
        (run2 / "execution.json").write_text(json.dumps({"stages": [], "cancelled": False, "complete": False}))
        report2 = build_report(run2)
        self.assertEqual(report2.exit_code, 2)
        self.assertTrue(report2.integrity_problems)

        run3 = make_run(self.project, "run-3", 0)
        (run3 / "execution.json").write_text(json.dumps({
            "stages": [{"id": "flow", "status": "failed"}], "cancelled": False, "complete": True,
        }))
        report3 = build_report(run3)
        self.assertEqual(report3.exit_code, 2)
        self.assertTrue(any("flow" in p for p in report3.integrity_problems))
        rendered = json.loads(render_json(report3))
        self.assertEqual(rendered["integrity"], "FAIL")
        self.assertTrue(rendered["integrity_problems"])

    def test_pass_contradicting_summary_records_fails_integrity(self):
        run = make_run(self.project, "run-1", 0)
        drc_dir = run / "stages/drc"
        drc_dir.mkdir(parents=True)
        (drc_dir / "drc-summary.json").write_text(json.dumps({"markers": 3, "violated_categories": 1}))
        report = build_report(run)
        self.assertEqual(report.exit_code, 2)
        self.assertTrue(any("drc" in p for p in report.integrity_problems))

        run2 = make_run(self.project, "run-2", 0, setup_s=5e-9)
        (run2 / "stages/signoff/slow/summary.txt").write_text(
            "clock clk 10.0\nsetup_ws_s -0.5e-9\nhold_ws_s 2e-10\nsetup_vio 2\nhold_vio 0\ndone 1\n"
        )
        # Re-hash evidence so hash verification passes and only summary contradiction fires
        data = json.loads((run2 / "result.json").read_text())
        data["stages"][1]["checks"][0]["evidence"][0]["sha256"] = _sha(run2 / "stages/signoff/slow/summary.txt")
        (run2 / "result.json").write_text(json.dumps(data))
        report2 = build_report(run2, verify=True)
        self.assertEqual(report2.changed, [])
        self.assertEqual(report2.exit_code, 2)
        self.assertTrue(any("timing_setup" in p for p in report2.integrity_problems))

        run3 = make_run(self.project, "run-3", 0)
        lvs_dir = run3 / "stages/lvs"
        lvs_dir.mkdir(parents=True)
        (lvs_dir / "lvs-summary.json").write_text(json.dumps({"match": False, "problems": ["net mismatch"]}))
        d3 = json.loads((run3 / "result.json").read_text())
        d3["stages"][0]["checks"].append({"id": "lvs", "status": "PASS", "message": "ok", "evidence": []})
        (run3 / "result.json").write_text(json.dumps(d3))
        report3 = build_report(run3)
        self.assertEqual(report3.exit_code, 2)
        self.assertTrue(any("lvs" in p for p in report3.integrity_problems))

        run4 = make_run(self.project, "run-4", 0)
        metrics_dir = run4 / "stages/librelane/runs/chipauto/final"
        metrics_dir.mkdir(parents=True)
        (metrics_dir / "metrics.json").write_text(json.dumps({"klayout__drc_error__count": 4}))
        report4 = build_report(run4)
        self.assertEqual(report4.exit_code, 2)
        self.assertTrue(any("drc" in p for p in report4.integrity_problems))

    def test_validation_run_dropping_required_gate_fails_integrity(self):
        run = make_run(self.project, "run-val", 0)
        data = json.loads((run / "result.json").read_text())
        data["kind"] = "validation"
        data["required_checks"] = ["toolchain", "elaboration"]
        data["stages"] = [
            {"id": "toolchain", "status": "succeeded", "artifacts": [],
             "checks": [{"id": "toolchain", "status": "PASS", "message": "ok", "evidence": [{"path": "artifacts/chip.gds", "sha256": _sha(run / "artifacts/chip.gds")}]}], "failed_ancestors": []},
            {"id": "elaboration", "status": "succeeded", "artifacts": [],
             "checks": [{"id": "elaboration", "status": "PASS", "message": "ok", "evidence": [{"path": "artifacts/chip.gds", "sha256": _sha(run / "artifacts/chip.gds")}]}], "failed_ancestors": []},
        ]
        (run / "result.json").write_text(json.dumps(data))
        report = build_report(run)
        self.assertEqual(report.exit_code, 2)
        self.assertTrue(any("configuration" in p for p in report.integrity_problems))

    def test_verify_catches_duplicate_conflict_missing_hash_escape_and_manifests(self):
        run = make_run(self.project, "run-1", 0)
        gds = run / "artifacts/chip.gds"
        data = json.loads((run / "result.json").read_text())
        # Duplicate artifact path with conflicting hash
        data["stages"].append({"id": "dup", "status": "succeeded", "failed_ancestors": [], "checks": [],
                               "artifacts": [{"path": "artifacts/chip.gds", "sha256": "0" * 64}]})
        # Evidence missing sha256
        data["stages"][1]["checks"][0]["evidence"][0]["sha256"] = ""
        # Escaping path
        data["stages"][0]["artifacts"].append({"path": "../outside.txt", "sha256": _sha(gds)})
        (run / "result.json").write_text(json.dumps(data))
        report = build_report(run, verify=True)
        self.assertIn("artifacts/chip.gds", report.changed)
        self.assertIn("stages/signoff/slow/summary.txt", report.changed)
        self.assertIn("../outside.txt", report.changed)
        self.assertEqual(report.exit_code, 2)

        run2 = make_run(self.project, "run-2", 0)
        (run2 / "toolchain.toml").write_text("edited\n")
        (run2 / "input-manifest.json").write_text(json.dumps([{"original": "a.v", "snapshot": "inputs/project/a.v", "sha256": "f" * 64}]))
        (run2 / "run-manifest.json").write_text(json.dumps({
            "toolchain_sha256": "1" * 64,
            "input_manifest_sha256": _sha(run2 / "input-manifest.json"),
        }))
        report2 = build_report(run2, verify=True)
        self.assertIn("toolchain.toml", report2.changed)
        self.assertIn("inputs/project/a.v", report2.changed)
        self.assertEqual(report2.exit_code, 2)

    def test_write_report_refuses_evidence_and_kit_area(self):
        from chipauto.report import write_report

        run = make_run(self.project, "run-1", 0)
        kit_parent = self.tmp / "pdks"
        kit = kit_parent / "demo-kit"
        kit.mkdir(parents=True)
        (run / "resolved-toolchain.json").write_text(json.dumps({"pdk_root": str(kit)}))

        # Recorded evidence outside artifacts/stages, even when tampered or deleted
        ev_path = run / "report" / "recorded.json"
        ev_path.parent.mkdir(parents=True)
        ev_path.write_text("{}")
        data = json.loads((run / "result.json").read_text())
        data["stages"][0]["artifacts"].append({"path": "report/recorded.json", "sha256": "0" * 64})
        data["stages"][0]["artifacts"].append({"path": "report/missing.json", "sha256": "1" * 64})
        (run / "result.json").write_text(json.dumps(data))

        report = build_report(run)
        for bad in (
            run / "result.json",
            run / "artifacts/chip.gds",
            run / "stages/signoff/slow/summary.txt",
            run / "report/recorded.json",
            run / "report/missing.json",
            kit / "out.html",
            kit_parent / "sibling.html",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ReportError):
                    write_report(report, bad, "html")

        # Allowed output outside run evidence and outside kit area
        good = self.tmp / "out.html"
        written = write_report(report, good, "html")
        self.assertEqual(written, good.resolve())
        self.assertIn("<!DOCTYPE html>", good.read_text())

        # When kit.parent contains the run, sibling output under kit.parent is allowed
        run_under = kit_parent / "project" / "builds" / "run-under"
        run_under.parent.parent.mkdir(parents=True)
        make_run(run_under.parent.parent, "run-under", 0)
        (run_under / "resolved-toolchain.json").write_text(json.dumps({"pdk_root": str(kit)}))
        rep_under = build_report(run_under)
        allowed = kit_parent / "allowed.txt"
        write_report(rep_under, allowed, "text")
        self.assertTrue(allowed.is_file())
        with self.assertRaises(ReportError):
            write_report(rep_under, kit / "blocked.txt", "text")

    def test_f4_summary_truncation_and_corrupt_values(self):
        # Timing PASS with missing done, corrupt setup_ws_s, or corrupt setup_vio fails integrity
        for label, body in (
            ("missing_done", "clock clk 10.0\nsetup_ws_s 5e-9\nhold_ws_s 2e-10\nsetup_vio 0\nhold_vio 0\n"),
            ("bad_setup_ws_s", "clock clk 10.0\nsetup_ws_s CORRUPT\nsetup_vio 0\ndone 1\n"),
            ("bad_setup_vio", "clock clk 10.0\nsetup_ws_s 5e-9\nsetup_vio CORRUPT\ndone 1\n"),
        ):
            with self.subTest(case=label):
                run = make_run(self.project, f"run-f4-{label}", 0)
                summary = run / "stages/signoff/slow/summary.txt"
                summary.write_text(body, encoding="utf-8")
                data = json.loads((run / "result.json").read_text())
                data["stages"][1]["checks"][0]["evidence"][0]["sha256"] = _sha(summary)
                (run / "result.json").write_text(json.dumps(data))
                report = build_report(run)
                self.assertEqual(report.exit_code, 2)
                self.assertEqual(report.integrity, "FAIL")

        # Corner with incomplete summary is fine when timing check is NOT RUN / BLOCKED
        run_nr = make_run(self.project, "run-f4-notrun", 2)
        summary_nr = run_nr / "stages/signoff/slow/summary.txt"
        summary_nr.write_text("clock clk 10.0\nsetup_ws_s 5e-9\n", encoding="utf-8")
        data_nr = json.loads((run_nr / "result.json").read_text())
        data_nr["stages"][1]["status"] = "blocked"
        data_nr["stages"][1]["failed_ancestors"] = ["flow"]
        data_nr["stages"][1]["checks"][0]["status"] = "NOT RUN"
        data_nr["stages"][1]["checks"][0]["evidence"] = []
        (run_nr / "result.json").write_text(json.dumps(data_nr))
        rep_nr = build_report(run_nr)
        self.assertEqual(rep_nr.integrity_problems, [])

    def test_f5_f6_pass_evidence_required_and_legitimate_nonpass_clean(self):
        # PASS without evidence is always an integrity problem (even when verify=False)
        run_bad = make_run(self.project, "run-f5-noev", 0)
        data = json.loads((run_bad / "result.json").read_text())
        data["stages"][0]["checks"][0]["evidence"] = []
        (run_bad / "result.json").write_text(json.dumps(data))
        rep_bad = build_report(run_bad, verify=False)
        self.assertEqual(rep_bad.exit_code, 2)
        self.assertTrue(any("evidence" in p for p in rep_bad.integrity_problems))

        # kind=build with required_checks=[] fails integrity
        run_empty_req = make_run(self.project, "run-f5-emptyreq", 0)
        data_req = json.loads((run_empty_req / "result.json").read_text())
        data_req["required_checks"] = []
        (run_empty_req / "result.json").write_text(json.dumps(data_req))
        rep_req = build_report(run_empty_req)
        self.assertEqual(rep_req.exit_code, 2)
        self.assertTrue(any("required_checks" in p for p in rep_req.integrity_problems))

        # Missing SHA-256 on recorded artifact fails integrity even when verify=False
        run_nosha = make_run(self.project, "run-f6-nosha", 0)
        data_sha = json.loads((run_nosha / "result.json").read_text())
        data_sha["stages"][0]["artifacts"][0]["sha256"] = ""
        (run_nosha / "result.json").write_text(json.dumps(data_sha))
        rep_sha = build_report(run_nosha, verify=False)
        self.assertEqual(rep_sha.exit_code, 2)
        self.assertTrue(any("SHA-256" in p for p in rep_sha.integrity_problems))

        # Legitimate BLOCKED / NOT RUN, kind="validate", and design-failed runs stay clean
        run_val = self.project / "builds/run-f5-validate"
        run_val.mkdir(parents=True)
        ev = run_val / "ev.txt"
        ev.write_text("ok\n", encoding="utf-8")
        ev_rec = [{"path": "ev.txt", "sha256": _sha(ev)}]
        (run_val / "result.json").write_text(json.dumps({
            "schema_version": 1, "kind": "validate", "exit_code": 0, "complete": True, "signoff_ready": False,
            "required_checks": ["toolchain", "elaboration", "configuration"],
            "stages": [
                {"id": cid, "status": "succeeded", "artifacts": [], "failed_ancestors": [],
                 "checks": [{"id": cid, "status": "PASS", "message": "ok", "evidence": ev_rec,
                             "input_hashes": {"x": _sha(ev)}}]}
                for cid in ("toolchain", "elaboration", "configuration")
            ],
        }))
        self.assertEqual(build_report(run_val).integrity, "PASS")

        run_blocked = self.project / "builds/run-f5-blocked"
        run_blocked.mkdir(parents=True)
        ev_b = run_blocked / "ev.txt"
        ev_b.write_text("fail\n", encoding="utf-8")
        ev_b_rec = [{"path": "ev.txt", "sha256": _sha(ev_b)}]
        (run_blocked / "result.json").write_text(json.dumps({
            "schema_version": 1, "kind": "build", "exit_code": 1, "complete": False, "signoff_ready": False,
            "required_checks": ["drc", "timing_setup"],
            "stages": [
                {"id": "drc", "status": "failed", "failure_kind": "design", "artifacts": [], "failed_ancestors": [],
                 "checks": [{"id": "drc", "status": "FAIL", "message": "marker", "evidence": ev_b_rec,
                             "input_hashes": {"x": _sha(ev_b)}}]},
                {"id": "signoff", "status": "blocked", "artifacts": [], "failed_ancestors": ["drc"],
                 "checks": [{"id": "timing_setup", "status": "NOT RUN", "message": "blocked", "evidence": []}]},
            ],
        }))
        rep_b = build_report(run_blocked)
        self.assertEqual(rep_b.integrity, "PASS")
        self.assertEqual(rep_b.exit_code, 1)

    def test_f7_malformed_inputs_do_not_crash_find_run_or_build_report(self):
        bad_utf8 = self.tmp / "utf8.toml"
        bad_utf8.write_bytes(b"\xff\xfe")
        with self.assertRaises(ReportError):
            find_run(bad_utf8)

        bad_build = self.tmp / "build.toml"
        bad_build.write_text('build = "not_a_table"\n', encoding="utf-8")
        with self.assertRaises(ReportError):
            find_run(bad_build)

        run = make_run(self.project, "run-f7", 0)
        (run / "stages/signoff/slow/summary.txt").write_text(
            "clock clk BADPERIOD\nsetup_ws_s 1e-9\nsetup_vio nan\ndone 1\n", encoding="utf-8"
        )
        rep = build_report(run)
        self.assertEqual(rep.timing[0]["period_ns"], None)
        self.assertEqual(rep.timing[0]["violations"], None)

    def test_f9_seconds_period_and_sentinel_slack(self):
        # Period written in seconds (e.g. 1e-7 s = 100 ns) must compute the right Fmax.
        run_sec = make_run(self.project, "run-f9-sec", 0)
        summary = run_sec / "stages/signoff/slow/summary.txt"
        summary.write_text("clock clk 1e-7\nsetup_ws_s 2e-8\nhold_ws_s 2e-10\nsetup_vio 0\nhold_vio 0\ndone 1\n")
        d = json.loads((run_sec / "result.json").read_text())
        d["stages"][1]["checks"][0]["evidence"][0]["sha256"] = _sha(summary)
        (run_sec / "result.json").write_text(json.dumps(d))
        rep_sec = build_report(run_sec)
        self.assertAlmostEqual(rep_sec.timing[0]["period_ns"], 100.0)
        self.assertAlmostEqual(rep_sec.timing[0]["fmax_mhz"], 1000.0 / 80.0)

        # No-path sentinel slack 1e+30 must fail integrity when timing_setup claims PASS.
        run_sent = make_run(self.project, "run-f9-sent", 0)
        s2 = run_sent / "stages/signoff/slow/summary.txt"
        s2.write_text("clock clk 10.0\nsetup_ws_s 1e+30\nhold_ws_s 2e-10\nsetup_vio 0\nhold_vio 0\ndone 1\n")
        d2 = json.loads((run_sent / "result.json").read_text())
        d2["stages"][1]["checks"][0]["evidence"][0]["sha256"] = _sha(s2)
        (run_sent / "result.json").write_text(json.dumps(d2))
        rep_sent = build_report(run_sent)
        self.assertEqual(rep_sent.exit_code, 2)
        self.assertEqual(rep_sent.integrity, "FAIL")


if __name__ == "__main__":
    unittest.main()
